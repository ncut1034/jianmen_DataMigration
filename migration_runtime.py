"""Interactive offline migration orchestration for the supported Jianmen release."""

import csv
from collections import defaultdict
from contextlib import contextmanager
import errno
import fcntl
import getpass
import hashlib
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import termios
import threading
import time
import urllib.error
import urllib.parse
import warnings

from migration_preflight import (
    ACCOUNT_MAPPING_REVIEW, ACCOUNT_SUFFIX_CONFIRMATION, BRIDGE_IMAGES, LICENSE_STATUS_ROUTE,
    LOCALHOST, SOURCE_COMPOSE_FILES,
    SYSTEMD_UNITS,
    PreflightError, assert_local_docker, compose_config, db_name, deployment_state, docker_rows,
    endpoint, gateway_endpoint, image_inventory, inspect, path_checks, read_initialized_target,
    resolve_ruoyi_jar, run, ruoyi_processes, source_compose_file, unit_state, user_limit_error,
    validate_stage_template,
)
from migration_output import (message, safe_text, section, show_compatibility, show_model_routes,
                              show_preflight, show_upgrade_preview)
from migration_tables import convert_html_tables
from migration_ownership import ownership_plan
from migration_networks import (CALLERS, OVERLAY, configured_networks, container_networks, model_endpoints,
                                network_overlay, patched_run_script, plan_routes, validate_requested_networks)


EARLY_COMMUNITY = ("initv4132", "initv4141", "initv4143", "initv4144",
                   "initv4145", "initv41451", "initv4147")
DEFAULT_PREVIEW_PORT = 18080
DEFAULT_STATE_DIR = Path("/opt/jianmen-migration-state")
GIB = 1024 ** 3
PROGRESS_INTERVAL = 30
DEFAULT_INITIAL_PASSWORD = "Jianmen2026"
INITIAL_PASSWORD_SPECIALS = """!"#$%&'()*+,-./:;<=>?@[]^_`{|}~"""
PG_CMD = 'export PGPASSWORD="$POSTGRES_PASSWORD"; '
VECTOR_CHECK_SQL = """
SELECT count(*), md5(string_agg(row_hash, '' ORDER BY id))
FROM (
    SELECT id, (row_number() OVER (ORDER BY id) - 1) / 10000 AS batch,
           md5(json_build_array(id, team_id, dataset_id, collection_id, vector::text)::text) AS row_hash
    FROM public.modeldata
) AS rows
GROUP BY batch ORDER BY batch
"""
LEGACY_WORKFLOW_CONFIG_JS = r"""
const legacyTypes = new Set(['userGuide', 'pluginConfig']);
const inputFields = {
    variables: 'variables', questionGuide: 'questionGuide', tts: 'ttsConfig',
    whisper: 'whisperConfig', scheduleTrigger: 'scheduledTriggerConfig',
    chatInputGuide: 'chatInputGuide', autoExecute: 'autoExecute', instruction: 'instruction'
};
const read = (document, path) => path.split('.').reduce((value, key) => value && value[key], document);
const isMissing = value => value === null || value === undefined;
const isObject = value => value && typeof value === 'object' && !Array.isArray(value);
const asQuestionGuide = value => typeof value === 'boolean'
    ? {open: value, customPrompt: ''} : value;
const stats = {documents: 0, nodes: 0, edges: 0, written: 0, issues: []};
for (const [collection, fields, prefix] of [
    ['apps', ['modules'], ''], ['app_versions', ['nodes'], ''],
    ['app_templates', ['nodes', 'modules'], 'workflow.']
]) {
    const documents = db.getCollection(collection);
    const query = {$or: fields.map(field => ({
        [prefix + field + '.flowNodeType']: {$in: Array.from(legacyTypes)}
    }))};
    documents.find(query).forEach(document => {
        try {
            const chatPath = prefix + 'chatConfig';
            const edgesPath = prefix + 'edges';
            const originalChat = read(document, chatPath);
            const originalEdges = read(document, edgesPath);
            if ((!isMissing(originalChat) && !isObject(originalChat)) ||
                (!isMissing(originalEdges) && !Array.isArray(originalEdges))) {
                throw Error('invalid config or edges');
            }
            const chat = Object.assign({}, originalChat || {});
            if (typeof chat.questionGuide === 'boolean') {
                chat.questionGuide = asQuestionGuide(chat.questionGuide);
            }
            const removed = new Set();
            const updates = {};
            let documentNodes = 0;
            for (const field of fields) {
                const nodesPath = prefix + field;
                const nodes = read(document, nodesPath);
                if (!Array.isArray(nodes)) continue;
                const old = nodes.filter(node => node && legacyTypes.has(node.flowNodeType));
                if (!old.length) continue;
                const nodeInputs = {};
                for (const node of old) {
                    if (nodeInputs[node.flowNodeType] || !node.nodeId || !Array.isArray(node.inputs)) {
                        throw Error('ambiguous or malformed config node');
                    }
                    const values = Object.create(null);
                    nodeInputs[node.flowNodeType] = values;
                    for (const input of node.inputs) {
                        if (!input || isMissing(input.value)) continue;
                        const key = input.key;
                        const known = Object.prototype.hasOwnProperty.call(inputFields, key)
                            || key === 'welcomeText' || key === 'welcomeQuestions';
                        if (!known || (node.flowNodeType === 'pluginConfig' && key !== 'instruction')) {
                            throw Error('unsupported config input');
                        }
                        if (Object.prototype.hasOwnProperty.call(values, key)) {
                            throw Error('duplicate config input');
                        }
                        values[key] = input.value;
                    }
                    removed.add(node.nodeId);
                }
                const guide = nodeInputs.userGuide || {};
                const plugin = nodeInputs.pluginConfig || {};
                const welcome = Object.assign({}, chat.welcomeConfig || {});
                if (isMissing(welcome.welcomeText)) {
                    welcome.welcomeText = isMissing(chat.welcomeText) ? guide.welcomeText : chat.welcomeText;
                }
                if (isMissing(welcome.welcomeQuestions)) welcome.welcomeQuestions = guide.welcomeQuestions;
                if (!isMissing(welcome.welcomeText) || !isMissing(welcome.welcomeQuestions)) {
                    if (isMissing(welcome.welcomeText)) delete welcome.welcomeText;
                    if (isMissing(welcome.welcomeQuestions)) delete welcome.welcomeQuestions;
                    chat.welcomeConfig = welcome;
                    if (!isMissing(welcome.welcomeText)) chat.welcomeText = welcome.welcomeText;
                }
                for (const [inputKey, chatKey] of Object.entries(inputFields)) {
                    if (!isMissing(chat[chatKey])) continue;
                    let value = guide[inputKey];
                    if (inputKey === 'instruction' && isMissing(value)) value = plugin.instruction;
                    if (isMissing(value)) continue;
                    if (inputKey === 'questionGuide') value = asQuestionGuide(value);
                    if (inputKey === 'variables') {
                        if (!Array.isArray(value) || !value.every(isObject)) {
                            throw Error('invalid variable settings');
                        }
                        value = value.map(item => Object.assign({}, item, {
                            description: isMissing(item.description) ? '' : item.description
                        }));
                    }
                    chat[chatKey] = value;
                }
                documentNodes += old.length;
                updates[nodesPath] = nodes.filter(node => !node || !legacyTypes.has(node.flowNodeType));
            }
            if (!documentNodes) return;
            updates[chatPath] = chat;
            if (Array.isArray(originalEdges)) {
                updates[edgesPath] = originalEdges.filter(edge =>
                    !edge || (!removed.has(edge.source) && !removed.has(edge.target)));
                stats.edges += originalEdges.length - updates[edgesPath].length;
            }
            stats.documents++;
            stats.nodes += documentNodes;
            if (apply) {
                const result = documents.updateOne({_id: document._id}, {$set: updates});
                if (result.modifiedCount !== 1) throw Error('workflow config update did not apply');
                stats.written++;
            }
        } catch (error) {
            stats.issues.push({collection: collection, id: String(document._id), reason: error.message});
        }
    });
}
print(JSON.stringify(stats));
"""
MONGO_CLI = (
    'mongo --quiet -u "$MONGO_INITDB_ROOT_USERNAME" '
    '-p "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin "$1"'
)
MONGO_SCRIPT_CLI = (
    'script=$(mktemp); trap \'rm -- "$script"\' 0; cat > "$script"; '
    + MONGO_CLI + ' "$script"'
)
MYSQL_CLI = (
    'export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; exec mysql -uroot '
    '--default-character-set=utf8mb4 --batch --raw --skip-column-names --database="$1"'
)
# Match the RuoYi built-in super administrator exclusion in mysql_aggregate.
ACCOUNT_SQL = """
SET SESSION TRANSACTION READ ONLY;
START TRANSACTION WITH CONSISTENT SNAPSHOT;
SELECT JSON_OBJECT('kind','dept','id',CAST(dept_id AS CHAR),'parent',CAST(parent_id AS CHAR),
                   'name',dept_name,'order',order_num)
FROM sys_dept WHERE status='0' AND del_flag='0' ORDER BY order_num,dept_id;
SELECT JSON_OBJECT('kind','user','id',CAST(user_id AS CHAR),'dept',CAST(dept_id AS CHAR),
                   'login',login_name,'name',user_name,'status',status,
                   'email',email,'phone',phonenumber)
FROM sys_user WHERE user_id<>1 AND del_flag='0' AND status IN ('0','1') ORDER BY user_id;
ROLLBACK;
"""


def fail(message):
    raise PreflightError(message)


def error_detail(exc):
    if isinstance(exc, PreflightError):
        return str(exc)
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"命令等待超时（{exc.timeout} 秒）"
    if isinstance(exc, json.JSONDecodeError):
        return f"JSON 格式无效（第 {exc.lineno} 行，第 {exc.colno} 列）"
    if isinstance(exc, OSError) and exc.strerror:
        return f"{type(exc).__name__}（{exc.strerror}）"
    return type(exc).__name__


def elapsed_time(start):
    seconds = int(time.monotonic() - start)
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes} 分 {seconds:02d} 秒" if minutes else f"{seconds} 秒"


def byte_count(size):
    if size < 1024 ** 2:
        return f"{size:,} 字节"
    if size < GIB:
        return f"{size / 1024 ** 2:.1f} MiB"
    return f"{size / GIB:.2f} GiB"


@contextmanager
def timed_task(label, *, measure=None, interval=PROGRESS_INTERVAL):
    start = time.monotonic()
    completed = threading.Event()

    def measured_progress():
        try:
            value = measure() if measure else ""
        except OSError:
            value = ""
        return f"，{value}" if value else ""

    def heartbeat():
        while not completed.wait(interval):
            message(f"{label}，已用 {elapsed_time(start)}{measured_progress()}。", "进度")

    message(f"{label}。", "开始")
    watcher = threading.Thread(target=heartbeat, daemon=True)
    watcher.start()
    try:
        yield
    except (PreflightError, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        detail = error_detail(exc)
        if detail.startswith(label):
            detail = detail[len(label):].lstrip(" ，。") or detail
        fail(f"{label}未完成，耗时 {elapsed_time(start)}。{detail}")
    finally:
        completed.set()
        watcher.join()
    message(f"{label}，耗时 {elapsed_time(start)}{measured_progress()}。", "完成")


def checked_process(args, *, timeout, stdin=None, stdout=None, stderr=None):
    result = subprocess.run(args, stdin=stdin, stdout=stdout, stderr=stderr,
                            timeout=timeout, check=False)
    if result.returncode:
        fail(f"命令退出码 {result.returncode}。")


def rsync_progress(output):
    size = os.fstat(output.fileno()).st_size
    offset = max(0, size - 8192)
    tail = os.pread(output.fileno(), size - offset, offset)
    matches = list(re.finditer(rb"(?:^|[\r\n])[ \t]*([0-9,]+)[ \t]+([0-9]+)%", tail))
    if matches:
        transferred, percent = matches[-1].groups()
        return f"rsync 报告 {percent.decode()}%，已传输 {byte_count(int(transferred.replace(b',', b'')))}"
    return ""


def dataset_file_reference_js(**parameters):
    declarations = [f"const {key}={json.dumps(value)};" for key, value in parameters.items()]
    return "\n".join(declarations + [Path(__file__).with_name("dataset_file_refs.js").read_text()])


class MigrationPaused(Exception):
    """The operator deferred a decision or closed the terminal input."""


def discard_pending_input():
    if os.isatty(0):
        termios.tcflush(0, termios.TCIFLUSH)


def confirm(label, message, *, default_continue=True):
    prompt = (f"[回车/1 {label}，2 暂停] " if default_continue
              else f"[1 {label}，2 暂停，回车继续等待] ")
    discard_pending_input()
    section(f"请确认 · {label}", minor=True)
    print(message, flush=True)
    while True:
        try:
            response = input(prompt).strip()
        except EOFError:
            raise MigrationPaused from None
        if response in ("1", label) or (not response and default_continue):
            print(f"已确认{label}。", flush=True)
            return
        if response in ("2", "暂停"):
            raise MigrationPaused
        discard_pending_input()
        if response:
            print("请输入 1 或 2。", flush=True)


def valid_initial_password(value):
    return (8 <= len(value) <= 15
            and re.search(r"[A-Z]", value) is not None
            and re.search(r"[a-z]", value) is not None
            and re.search(r"[0-9]", value) is not None
            and all(re.fullmatch(r"[A-Za-z0-9]", char) or char in INITIAL_PASSWORD_SPECIALS
                    for char in value))


def read_initial_password():
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            while True:
                discard_pending_input()
                value = getpass.getpass("请输入迁移账号统一初始密码（回车采用 Jianmen2026）：")
                if not value:
                    return DEFAULT_INITIAL_PASSWORD
                if not valid_initial_password(value):
                    print("密码须为 8～15 位，包含大写、小写英文字母及数字。"
                          f"可选符号为 {INITIAL_PASSWORD_SPECIALS}。", flush=True)
                    continue
                repeated = ""
                while not repeated:
                    discard_pending_input()
                    repeated = getpass.getpass("请再次输入统一初始密码（回车继续等待）：")
                if repeated == value:
                    return value
                print("两次密码输入不一致，请重试。", flush=True)
        except EOFError:
            raise MigrationPaused from None
        except getpass.GetPassWarning:
            fail("需要支持隐藏输入的交互式终端来选择初始密码。")


def save_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as out:
        json.dump(value, out, ensure_ascii=False, indent=2)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    temporary.replace(path)
    sync_dir(path.parent)


def sync_dir(path):
    fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_run_script(path, content, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".jianmen-run-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content)
            os.fchmod(handle.fileno(), mode)
            handle.flush()
            os.fsync(handle.fileno())
            temporary.replace(path)
            sync_dir(path.parent)
        finally:
            if temporary.exists():
                temporary.unlink()


def capture_files(paths):
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths
            if path.is_file()}


def directory_identity(path):
    if path.is_symlink() or not path.is_dir():
        fail(f"无法核对原始数据目录：{path}。")
    stat = path.stat()
    return [stat.st_dev, stat.st_ino]


def source_files(legacy):
    return [legacy / f for f in ("docker-compose.yml", "config.json", ".env",
                                  "ry/docker-compose-mysql.yml", "ry/.env")]


def target_files(target):
    return [target / f for f in ("docker-compose.yml", ".env", "run.sh",
                                  ".images", "nginx/nginx.conf.template")]


def capture_manual_ruoyi(legacy, jar, unit):
    processes = ruoyi_processes(legacy, jar)
    if any(path != jar for path in processes.values()):
        fail(f"运行中的若依 JAR 与选定路径不一致：{jar}。请核对 --ruoyi-jar。")
    if not processes and unit["ActiveState"] != "active":
        return None
    if len(processes) != 1:
        fail("无法唯一确认运行中的若依进程，请核对服务和 --ruoyi-jar。")
    pid = next(iter(processes))
    if unit["ActiveState"] == "active":
        main_pid = run(["systemctl", "show", "-p", "MainPID", "--value",
                        "jianmen-admin.service"], "核对若依进程归属").strip()
        if main_pid != str(pid):
            fail("若依进程和 systemd MainPID 不一致。")
        return None
    proc = Path("/proc") / str(pid)
    status = dict(line.split(":", 1) for line in (proc / "status").read_text().splitlines())
    uids = {int(value) for value in status["Uid"].split()}
    gids = {int(value) for value in status["Gid"].split()}
    if len(uids) != 1 or len(gids) != 1:
        fail("手工启动的若依使用了复杂用户身份，请先通过 systemd 接管。")
    uid, gid = uids.pop(), gids.pop()
    if uid and int(status["CapEff"].strip(), 16):
        fail("手工启动的若依依赖额外 Linux capability，请先通过 systemd 接管。")
    environment = (proc / "environ").read_bytes().split(b"\0")
    return {
        "pid": pid, "argv": [os.fsdecode(x) for x in (proc / "cmdline").read_bytes().split(b"\0") if x],
        "cwd": str((proc / "cwd").resolve(strict=True)),
        "exe": str((proc / "exe").resolve(strict=True)),
        "env": dict(os.fsdecode(x).split("=", 1) for x in environment if b"=" in x),
        "uid": uid, "gid": gid, "groups": [int(x) for x in status["Groups"].split()],
    }


def snapshot_copy(source, dest):
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile() as output:
        with timed_task(f"复制数据 {source} → {dest}", measure=lambda: rsync_progress(output)):
            checked_process(
                ["rsync", "-aHAXS", "--numeric-ids", "--info=progress2,name0", "--outbuf=N",
                 "--", str(source) + "/", str(dest) + "/"],
                stdout=output, stderr=subprocess.PIPE, timeout=14400,
            )


def verify_copy(source, dest):
    with timed_task(f"校验数据副本 {dest}"):
        diff = run(["rsync", "-aHAXSci", "--numeric-ids", "--delete", "--dry-run", "--",
                    str(source) + "/", str(dest) + "/"], f"对比源目录 {source}", timeout=14400)
        if diff.strip():
            fail("副本与已冻结的源数据不一致。")


def container_stop(names, *, storage=True):
    if not names:
        return
    grace = "120" if storage else "30"
    run(["docker", "stop", "--time", grace, *names], "停止已识别的容器", timeout=600)
    states = json.loads(run(["docker", "inspect", *names], "核对容器退出状态"))
    for item in states:
        state = item["State"]
        if state["Running"] or (storage and (state["OOMKilled"] or state["ExitCode"] == 137)):
            fail(f"容器 {item['Name']} 未正常关闭。请检查后执行回滚，重新生成一致性备份。")


def mongo_stopped_cleanly(container):
    state = json.loads(run(["docker", "inspect", "--format", "{{json .State}}", container],
                           f"检查 MongoDB 容器 {container} 的关停状态"))
    if state["Running"]:
        return False
    if state["Status"] != "exited" or state["OOMKilled"] or state["ExitCode"] != 0:
        fail(f"MongoDB 容器 {container} 未正常关停（状态 {state['Status']}，"
             f"退出码 {state['ExitCode']}，OOM={state['OOMKilled']}）。请检查容器日志。")
    return True


def stop_mongo(container):
    # Ask mongod to flush its journal. Docker's exec client can outlive mongod.
    try:
        subprocess.run(
            ["docker", "exec", container, "sh", "-ec", MONGO_CLI + ' --eval "$2"',
             "mongo", "admin", "db.adminCommand({shutdown:1,timeoutSecs:60})"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90, check=False,
        )
    except subprocess.TimeoutExpired:
        print(f"MongoDB 容器 {container} 的关停命令等待了 90 秒，继续检查容器状态。", flush=True)
    except OSError:
        fail(f"无法向 MongoDB 容器 {container} 发送关停命令。")
    until = time.monotonic() + 90
    while time.monotonic() < until:
        if mongo_stopped_cleanly(container):
            return
        time.sleep(2)
    fail(f"等待 MongoDB 容器 {container} 安全关停超时（90 秒）。")


def restart_policies(groups):
    containers = [row["container"] for group in groups.values() for row in group.values()]
    inspections = json.loads(run(["docker", "inspect", *containers], "记录旧版容器自启策略"))
    return {item["Name"].lstrip("/"): item["HostConfig"]["RestartPolicy"] for item in inspections}


def source_compose_args(path, project):
    return ["docker", "compose", "--project-directory", str(path.parent), "-f", str(path),
            "-p", project]


def state_directory_parent(legacy, target, work):
    if any(base == work or base in work.parents or work in base.parents for base in (legacy, target)):
        fail("迁移状态目录必须独立于新旧部署目录。请指定同文件系统的独立目录。")
    parent = next(path for path in (work, *work.parents) if path.exists() or path.is_symlink())
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
        fail(f"迁移状态目录或其最近父目录不可写：{parent}。")
    if parent == work:
        info = work.stat()
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
            fail(f"迁移状态目录必须属于 root 且权限为 0700：{work}。")
    return parent


def read_account_map(path):
    if path is None:
        return {}
    def unique_ids(pairs):
        result = {}
        for user_id, username in pairs:
            if user_id in result:
                fail(f"账号映射文件重复指定旧用户 ID {user_id}。")
            result[user_id] = username
        return result

    try:
        overrides = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_ids)
    except (OSError, ValueError):
        fail(f"无法读取账号映射 JSON：{path}。")
    if not isinstance(overrides, dict) or not all(isinstance(value, str) for value in overrides.values()):
        fail("账号映射文件必须是旧用户 ID 到新账号字符串的 JSON 对象。")
    return overrides


def discover_model_routes(sources, target, endpoints, requested, previous=()):
    if not endpoints:
        return []
    services = sources["fastgpt"]
    callers = {caller: services.get(legacy, {}).get("container") for caller, legacy in CALLERS.items()}
    stopping = {row.get("container") for group in sources.values() for row in group.values()}
    configured = configured_networks(target)
    return plan_routes(endpoints, container_networks(), callers, stopping, requested, configured, previous)


def inspect_migration(legacy, target, *, work=DEFAULT_STATE_DIR, port=DEFAULT_PREVIEW_PORT,
                      host=LOCALHOST, query_data=True, ruoyi_jar=None, account_overrides=None,
                      model_networks=None):
    for name in ("dataset_file_refs.js", "migrate_members.js", "workflow_links.js", "workflow_settings.js",
                 "migrate_ownership.js"):
        bundled = Path(__file__).with_name(name)
        if not bundled.is_file() or not os.access(bundled, os.R_OK):
            fail(f"迁移脚本目录缺少文件或不可读：{bundled}。")
    report = inspect(legacy, target, query_data=query_data, ruoyi_jar=ruoyi_jar)
    blockers = report["needs_review"]
    requested = sorted(set(model_networks or ()))
    validate_requested_networks(requested)
    report["model_network_routes"] = []
    if query_data:
        services = report["source_containers"]["fastgpt"]
        old = compose_config(legacy / "docker-compose.yml")
        target_compose = compose_config(target / "docker-compose.yml", target / ".env")
        endpoints = model_endpoints(services, db_name(old["services"]["fastgpt"]["environment"]["MONGODB_URI"]))
        report["model_network_routes"] = discover_model_routes(report["source_containers"], target_compose,
                                                               endpoints, requested)
        if network_overlay(report["model_network_routes"], target_compose)["services"]:
            if (target / OVERLAY).exists() or (target / OVERLAY).is_symlink():
                blockers.append(f"新版目录已有 {OVERLAY}，请核实上一次迁移状态或使用独立的初始化部署。")
            try:
                patched_run_script((target / "run.sh").read_text(encoding="utf-8"))
            except PreflightError as exc:
                blockers.append(str(exc))
    state = report["state_directory"] = {"path": str(work), "exists": work.is_dir()}
    if state["exists"]:
        info = work.stat()
        state.update(owner_uid=info.st_uid, mode=f"{stat.S_IMODE(info.st_mode):04o}")
    source_bytes = sum(report["source_data_allocated_bytes"].values())
    required = source_bytes * 4 + GIB
    disk = report["migration_disk"] = {"required_bytes": required, "source_bytes": source_bytes}
    try:
        parent = state_directory_parent(legacy, target, work)
    except PreflightError as exc:
        blockers.append(str(exc))
    else:
        target_data = target / "data"
        target_disk = target_data if target_data.is_dir() else target
        device = parent.stat().st_dev
        same_filesystem = device == target.stat().st_dev == target_disk.stat().st_dev
        state.update(existing_directory=str(parent), device=device, target_device=target_disk.stat().st_dev,
                     same_filesystem=same_filesystem)
        if not same_filesystem:
            blockers.append(f"状态目录 {work} 必须与新版部署及 data 位于同一文件系统。")
        if (work / "target-data.before").exists() or (work / "target-data.before").is_symlink():
            blockers.append("状态目录已保存新版初始数据。新迁移请使用新的状态目录。")
        ledger = work / "state.json"
        if ledger.is_file():
            try:
                saved = load_json(ledger)
                state["phase"] = saved["phase"]
                if (saved["legacy"], saved["target"]) != (str(legacy), str(target)):
                    blockers.append("状态目录属于另一组部署路径。")
                elif saved["phase"] in ("accepted", "rolled_back"):
                    blockers.append("此状态目录已验收或回滚。新迁移请使用新的状态目录。")
            except (OSError, ValueError, TypeError, KeyError):
                blockers.append(f"无法读取迁移状态：{ledger}。")
        available = shutil.disk_usage(parent).free
        disk["available_bytes"] = available
        if available < required:
            blockers.append(f"状态目录文件系统空间不足，需 {required / GIB:.2f} GiB，"
                            f"可用 {available / GIB:.2f} GiB。")

    preview = report["preview_binding"] = {"host": host, "port": port, "available": False}
    try:
        check_preview_ports(port, host)
    except PreflightError as exc:
        blockers.append(str(exc))
    else:
        preview["available"] = True

    mapping = report["account_mapping"] = {"status": "skipped" if not query_data else "unavailable"}
    users = report["ruoyi_counts"]
    if users is None:
        return report
    if ACCOUNT_MAPPING_REVIEW in blockers:
        blockers.remove(ACCOUNT_MAPPING_REVIEW)
    confirmations = report["operator_confirmations"]
    if ACCOUNT_SUFFIX_CONFIRMATION in confirmations:
        confirmations.remove(ACCOUNT_SUFFIX_CONFIRMATION)
    overrides = account_overrides or {}
    auto_suffix = bool(users["conflicting_target_logins"] and not overrides)
    mysql = report["source_containers"]["mysql"]["mysql"]["container"]
    database = compose_config(legacy / SOURCE_COMPOSE_FILES["mysql"])["services"]["mysql"]
    database = database.get("environment", {}).get("MYSQL_DATABASE") or "ry"
    try:
        text = run(["docker", "exec", "-i", mysql, "sh", "-ec", MYSQL_CLI, "mysql", database],
                   f"预演账号与部门映射（容器 {mysql}）", stdin=ACCOUNT_SQL)
        accounts, orgs = build_account_plan([json.loads(line) for line in text.splitlines()], overrides,
                                            auto_suffix=auto_suffix)
    except (PreflightError, ValueError) as exc:
        detail = str(exc) if isinstance(exc, PreflightError) else "旧版 MySQL 返回的账号数据格式无效。"
        mapping.update(status="failed", error=detail)
        blockers.append(detail)
    else:
        mapping.update(status="ok", users=len(accounts), departments=len(orgs),
                       unassigned=sum(user["org"] == "unassigned" for user in accounts),
                       overrides=len(overrides), auto_suffix=auto_suffix)
        if auto_suffix:
            confirmations.append(ACCOUNT_SUFFIX_CONFIRMATION)
    return report


class Migration:
    def __init__(self, legacy, target, work, port, account_map_file=None, *, preview_host=None,
                 ruoyi_jar=None, model_aliases=None, legacy_origins=None, retained_embeddings=None,
                 convert_html_tables=False, text_model_aliases=None, model_networks=None):
        self.legacy = legacy
        self.target = target
        self.work = work
        self.requested_port = port
        self.requested_host = preview_host
        self.port = port if port is not None else DEFAULT_PREVIEW_PORT
        self.preview_host = preview_host or LOCALHOST
        self.account_map_file = account_map_file
        self.ruoyi_jar = ruoyi_jar.resolve() if ruoyi_jar is not None else None
        self.model_aliases = model_aliases
        self.text_model_aliases = text_model_aliases
        self.model_networks = sorted(set(model_networks)) if model_networks is not None else None
        self.legacy_origins = legacy_origins
        self.retained_embeddings = sorted(set(retained_embeddings)) if retained_embeddings else None
        self.convert_html_tables = convert_html_tables
        self.ledger = work / "state.json"
        self.backup = work / "backup"
        self.target_seed_backup = work / "target-data.before"
        self.target_activation = work / "target-activation.json"
        self.state = None

    def update(self, **fields):
        self.state.update(fields)
        save_json(self.ledger, self.state)

    def execute(self, command):
        if os.geteuid():
            fail("迁移和回滚需要 root。请使用 sudo 运行。")
        if not os.isatty(0):
            fail("迁移和回滚要求交互式终端。")
        state_directory_parent(self.legacy, self.target, self.work)
        os.umask(0o077)
        self.work.mkdir(mode=0o700, parents=True, exist_ok=True)
        state_directory_parent(self.legacy, self.target, self.work)
        with (self.work / "lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fail("已有进程正在使用此迁移状态目录。")
            # Also serialize jobs using different state directories on the same host.
            with Path("/run/jianmen-migration.lock").open("a") as host_lock:
                try:
                    fcntl.flock(host_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    fail("本机已有迁移或回滚正在运行。")
                try:
                    self.run_locked(command)
                except MigrationPaused:
                    if self.state is None:
                        print("已暂停。重新执行同一命令可从预检开始。", flush=True)
                    else:
                        print(f"已暂停。请用相同参数重新执行 {command}。状态目录：{self.work}",
                              flush=True)
                except (PreflightError, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
                    phase = self.state["phase"] if self.state else "preflight"
                    attempt = self.state.get("attempt") if self.state else None
                    context = f"阶段 {phase}" + (f"，候选 {attempt}" if attempt else "")
                    raise PreflightError(f"{context}。{error_detail(exc)}") from None

    def run_locked(self, command):
        assert_local_docker()
        if self.ledger.exists():
            self.state = load_json(self.ledger)
            if (self.state.get("legacy"), self.state.get("target")) != (
                str(self.legacy), str(self.target)
            ):
                fail("此状态目录属于另一组部署路径。")
            recorded_jar = self.state.get("ruoyi_jar")
            if recorded_jar:
                if self.ruoyi_jar is not None and str(self.ruoyi_jar) != recorded_jar:
                    fail("本次迁移的若依 JAR 路径与状态记录不一致。")
                self.ruoyi_jar = Path(recorded_jar)
            self.ruoyi_jar = resolve_ruoyi_jar(self.legacy, self.ruoyi_jar)
        if command == "rollback":
            self.rollback()
        else:
            if self.state is not None:
                path_checks(self.legacy, self.target, self.ruoyi_jar)
                if self.model_networks is not None and self.model_networks != self.state.get("model_networks", []):
                    if self.state["cutover_started"] or self.state["phase"] in ("accepted", "rolling_back", "rolled_back"):
                        fail("候选已切换或进入回滚，不能再修改模型网络。")
                    validate_requested_networks(self.model_networks)
                    self.update(model_networks=self.model_networks)
                if self.model_aliases is not None and self.model_aliases != self.state.get("model_aliases", {}):
                    if self.state["phase"] not in ("stopping", "frozen", "validation_pending") or self.state["cutover_started"]:
                        fail("本次候选已完成验证或已切换，模型映射不能再修改。")
                    self.update(model_aliases=self.model_aliases)
                if self.text_model_aliases is not None and self.text_model_aliases != self.state.get("text_model_aliases", {}):
                    if self.state["cutover_started"] or self.state["phase"] in ("accepted", "rolled_back", "rolling_back"):
                        fail("候选已切换或进入回滚，不能再修改文本理解模型映射。")
                    self.update(text_model_aliases=self.text_model_aliases)
                if self.retained_embeddings is not None and self.retained_embeddings != self.state.get(
                    "retained_embeddings", []
                ):
                    if self.state["phase"] not in ("stopping", "frozen", "validation_pending") or self.state["cutover_started"]:
                        fail("本次候选已完成验证或已切换，停用嵌入模型的保留设置不能再修改。")
                    self.update(retained_embeddings=self.retained_embeddings)
                if self.legacy_origins is not None and not self.state["cutover_started"]:
                    self.update(legacy_origins=self.legacy_origins)
                if self.convert_html_tables and not self.state.get("convert_html_tables"):
                    if self.state["cutover_started"] or self.state["phase"] in ("accepted", "rolling_back", "rolled_back"):
                        fail("该迁移已进入切换或回滚，表格转换只能在切换前启用。")
                    self.update(convert_html_tables=True)
            self.migrate()

    def initialize(self):
        section("迁移预检")
        overrides = read_account_map(self.account_map_file)
        report = inspect_migration(self.legacy, self.target, work=self.work, port=self.port,
                                   host=self.preview_host, ruoyi_jar=self.ruoyi_jar,
                                   account_overrides=overrides, model_networks=self.model_networks)
        blockers = report["needs_review"]
        if blockers:
            show_preflight(report, for_migration=True)
            fail("预检有阻塞，旧服务未停机。请按上方提示处理后重试。")
        for warning in report["warnings"]:
            message(warning, "警告")
        show_model_routes(report["model_network_routes"])
        old = report["source_containers"]
        units = report["source_units"]
        if any(details["UnitFileState"] not in ("enabled", "enabled-runtime", "disabled", "")
               or details["ActiveState"] not in ("active", "inactive", "failed")
               for details in units.values()):
            fail("旧版 systemd 状态超出支持范围。请先处理服务状态。")
        if any(row["state"] not in ("running", "exited", "created")
               for group in old.values() for row in group.values()):
            fail("旧版存在暂停或重启中的容器。请先确认服务状态。")
        self.ruoyi_jar = Path(report["ruoyi_jar"])
        manual_ruoyi = capture_manual_ruoyi(self.legacy, self.ruoyi_jar, units["jianmen-admin.service"])
        if not old["fastgpt"] or "mysql" not in old["mysql"]:
            fail("无法识别旧版 Compose 项目。请先启动并完成只读预检。")
        target_seed = directory_identity(self.target / "data")
        bytes_to_copy = report["migration_disk"]["source_bytes"]
        auto_suffix = report["account_mapping"]["auto_suffix"]
        if auto_suffix:
            confirm("后缀", "发现目标账号重名。保留原带字母账号，冲突数字账号均追加 _旧用户ID。"
                    "如需自定义映射，选 2 暂停，再用 --account-map-file 指定映射。")
        preview = f"临时验收地址：http://{self.preview_host}:{self.port}。"
        if not IPv4Address(self.preview_host).is_loopback:
            preview += "请确认仅可信的运维局域网可访问。"
        initial_password = read_initial_password()
        confirm("停机", f"将暂停已激活的新版和旧版服务，创建旧版冷备并构建隔离候选。"
                f"有效用户 {report['ruoyi_counts']['active_users']}，"
                f"部门 {report['ruoyi_counts']['active_departments']}，"
                f"冷备源目录约 {bytes_to_copy / (1024 ** 3):.2f} GiB。{preview}",
                default_continue=False)
        self.state = {
            "legacy": str(self.legacy), "target": str(self.target), "phase": "stopping",
            "units": units, "source": old, "source_mounts": report["source_bind_mounts"],
            "ruoyi_jar": str(self.ruoyi_jar),
            "restart_policies": restart_policies(old),
            "manual_ruoyi": manual_ruoyi, "preview_port": self.port,
            "preview_host": self.preview_host, "target_project": report["target_project"],
            "target_seed": target_seed,
            "account_overrides": overrides, "account_auto_suffix": auto_suffix,
            "model_aliases": self.model_aliases or {},
            "text_model_aliases": self.text_model_aliases or {},
            "model_networks": self.model_networks or [],
            "model_network_routes": report["model_network_routes"],
            "retained_embeddings": self.retained_embeddings or [],
            "legacy_origins": self.legacy_origins or [],
            "convert_html_tables": self.convert_html_tables,
            "source_files": capture_files(source_files(self.legacy)),
            "target_files": capture_files(target_files(self.target)),
            "image_ids": report["image_ids"], "attempt": None,
            "source_bytes": bytes_to_copy,
            "snapshot_ready": False, "cutover_started": False,
        }
        save_json(self.ledger, self.state)
        return initial_password

    def target_containers(self):
        return deployment_state(docker_rows(), self.legacy, self.target,
                                self.state["target_project"])[1]

    def stop_initialized_target(self):
        if directory_identity(self.target / "data") != self.state["target_seed"]:
            fail("新版初始数据目录已变化，请核实后再迁移。")
        containers = self.target_containers()
        if containers:
            running = {row["service"] for row in containers if row["state"] == "running"}
            if {"glowlink-gateway", "glowlink-mongo", "glowlink-aiproxy-pg"} <= running:
                authorization, _ = read_initialized_target(self.target, self.target_compose(), containers)
                save_json(self.target_activation, authorization)
            if not self.target_activation.is_file():
                fail("尚未取得新版激活记录，请启动新版后重试。")
            self.stop_target()
        if not self.target_activation.is_file():
            fail("尚未取得新版激活记录，请启动新版后重试。")
        if self.target_containers():
            fail("新版初始服务仍存在，无法继续迁移。")

    def stop_target(self):
        compose = self.target / "docker-compose.yml"
        project = self.state.get("target_project") or self.target_compose()["name"]
        args = source_compose_args(compose, project) + ["--env-file", str(self.target / ".env")]
        _, containers = deployment_state(docker_rows(), self.legacy, self.target, project)
        overlay = self.target / OVERLAY
        configs = {str(compose)}
        if overlay.is_file():
            args += ["-f", str(overlay)]
            configs.add(f"{compose},{overlay}")
        if any(row["project"] != project or row["config"] not in configs for row in containers):
            fail("新版 Compose 项目与记录不一致，拒绝停止其他部署。")
        if any(row["state"] not in ("running", "created", "exited", "dead") for row in containers):
            fail("新版有暂停或重启中的容器，请先处理其状态。")
        running = {row["service"]: row["container"] for row in containers if row["state"] == "running"}
        mongo = running.pop("glowlink-mongo", None)
        storage = {"glowlink-vector", "glowlink-aiproxy-pg", "glowlink-redis", "glowlink-minio"}
        apps = [name for service, name in running.items() if service not in storage]
        if apps:
            # Stop by the verified container IDs/names to avoid Compose waiting on
            # the dependency graph while MongoDB is intentionally still running.
            container_stop(apps, storage=False)
        if mongo:
            run(["docker", "update", "--restart=no", mongo], "暂时关闭新版 MongoDB 自启")
            stop_mongo(mongo)
        container_stop([name for service, name in running.items() if service in storage])
        run(args + ["down", "--timeout", "120"],
            "停止新版 Glowlink", cwd=self.target, timeout=900)

    def quiesce(self):
        units = self.state["units"]
        for unit, details in units.items():
            enabled = details["UnitFileState"]
            if enabled in ("enabled", "enabled-runtime"):
                flags = ["--runtime"] if enabled == "enabled-runtime" else []
                run(["systemctl", *flags, "disable", unit], f"暂时关闭 {unit} 自启动")
        if units["jianmen-admin.service"]["LoadState"] == "loaded":
            run(["systemctl", "stop", "jianmen-admin.service"], "停止旧若依服务", timeout=180)
        manual = self.state["manual_ruoyi"]
        processes = ruoyi_processes(self.legacy, self.ruoyi_jar)
        if manual and processes == {manual["pid"]: self.ruoyi_jar}:
            os.kill(manual["pid"], signal.SIGTERM)
            until = time.monotonic() + 90
            while ruoyi_processes(self.legacy, self.ruoyi_jar) and time.monotonic() < until:
                time.sleep(1)
        if ruoyi_processes(self.legacy, self.ruoyi_jar):
            fail("仍有旧若依进程在运行。")
        groups = self.state["source"]
        # Shut down frontends before stopping MongoDB, PG, object storage and Redis.
        rows = docker_rows()
        existing = {row[0] for row in rows} & self.state["restart_policies"].keys()
        if existing:
            run(["docker", "update", "--restart=no", *sorted(existing)], "暂时关闭旧容器自启")
        running = {row[0] for row in rows if row[1] == "running"}
        for storage in (False, True):
            names = [row["container"] for service, row in groups["fastgpt"].items()
                     if (service in self.state["source_mounts"]) == storage
                     and row["container"] in running]
            mongo_name = groups["fastgpt"].get("mongo", {}).get("container")
            if storage and mongo_name in names:
                stop_mongo(mongo_name)
                names.remove(mongo_name)
            container_stop(names, storage=storage)
        mongo = groups["fastgpt"].get("mongo", {})
        if mongo.get("state") == "running" and not mongo_stopped_cleanly(mongo["container"]):
            fail(f"旧版 MongoDB 容器 {mongo['container']} 仍在运行。")
        mysql_name = groups["mysql"]["mysql"]["container"]
        if mysql_name in running:
            container_stop([mysql_name])
        if units["ry-mysql.service"]["LoadState"] == "loaded":
            run(["systemctl", "stop", "ry-mysql.service"], "停止旧 MySQL 服务", timeout=180)
        self.assert_source_stopped()
        self.update(phase="frozen")

    def assert_source_stopped(self):
        source_files_expected = {str(self.legacy / "docker-compose.yml"),
                                 str(self.legacy / "ry/docker-compose-mysql.yml")}
        names = {row["container"] for group in self.state["source"].values()
                 for row in group.values()}
        rows = docker_rows()
        if any((row[0] in names or source_compose_file(row[4]) in source_files_expected)
               and row[1] not in ("exited", "created", "dead") for row in rows):
            fail("旧版容器仍可能写入源数据，当前操作已停止。")
        active = [row[0] for row in rows if row[1] not in ("exited", "created", "dead")]
        if active:
            mounts = json.loads(run(["docker", "inspect", *active], "排查仍挂载旧数据的容器"))
            roots = (self.legacy / "data", self.legacy / "ry/data")
            for item in mounts:
                for mount in item["Mounts"]:
                    if mount["Type"] != "bind" or not mount["RW"]:
                        continue
                    source = Path(mount["Source"]).resolve()
                    if any(root == source or root in source.parents or source in root.parents
                           for root in roots):
                        fail(f"仍有可写挂载覆盖旧版目录：{item['Name']}。")
        if ruoyi_processes(self.legacy, self.ruoyi_jar):
            fail("旧若依仍可能写入源数据，当前操作已停止。")
        for unit in SYSTEMD_UNITS:
            if unit_state(unit).get("ActiveState") not in ("inactive", "failed"):
                fail(f"{unit} 仍可能启动旧版，当前操作已停止。")

    def ensure_backup(self):
        self.assert_source_stopped()
        if capture_files(source_files(self.legacy)) != self.state["source_files"]:
            fail("旧版部署配置在迁移期间被修改。请核对后回滚并开启新的迁移。")
        if self.backup.exists():
            if not (self.backup / "complete.json").is_file():
                fail("备份目录缺少完成标记，需要人工核实。")
            print("正在核对已有冷备与冻结的源数据。", flush=True)
            verify_copy(self.legacy / "data", self.backup / "fastgpt")
            verify_copy(self.legacy / "ry/data", self.backup / "mysql")
            if not self.state["snapshot_ready"]:
                self.update(snapshot_ready=True)
            print("已核对现有冷备和冻结的源数据完全一致，继续使用本次冷备。", flush=True)
            return
        partial = self.work / ("backup-partial-" + secrets.token_hex(4))
        partial.mkdir()
        snapshot_copy(self.legacy / "data", partial / "fastgpt")
        snapshot_copy(self.legacy / "ry/data", partial / "mysql")
        self.assert_source_stopped()
        verify_copy(self.legacy / "data", partial / "fastgpt")
        verify_copy(self.legacy / "ry/data", partial / "mysql")
        configs = partial / "config"
        configs.mkdir()
        for file in source_files(self.legacy):
            if file.is_file():
                name = str(file.relative_to(self.legacy)).replace("/", "-")
                (configs / name).write_bytes(file.read_bytes())
        save_json(partial / "complete.json", {"source_files": self.state["source_files"]})
        with timed_task(f"持久化冷备 {partial}"):
            run(["sync", "-f", str(partial)], "写入文件系统", timeout=3600)
        partial.rename(self.backup)
        sync_dir(self.work)
        self.update(snapshot_ready=True)
        print(f"冷备已完成并校验：{self.backup}", flush=True)

    def validate_config(self):
        if capture_files(target_files(self.target)) != self.state["target_files"]:
            fail("目标部署配置在迁移期间被修改，请检查变更。")
        current_project = self.target_compose()["name"]
        if current_project != self.state.get("target_project", current_project):
            fail("新版 Compose 项目名在迁移期间被修改，请检查部署环境。")
        if image_inventory(self.state["image_ids"]) != self.state["image_ids"]:
            fail("预检记录的镜像标签已变化，请核实镜像后重新开立迁移。")

    def source_image_ids(self):
        result = {}
        for group, relative in SOURCE_COMPOSE_FILES.items():
            running = {name: row for name, row in self.state["source"][group].items()
                       if row["state"] == "running"}
            # Older state files only recorded the image IDs indexed by the Compose tags.
            configs = (compose_config(self.legacy / relative)["services"]
                       if any("image_id" not in row for row in running.values()) else {})
            images = {}
            for name, row in running.items():
                image = row.get("image_id")
                if image is None:
                    image = self.state["image_ids"].get(configs[name]["image"])
                if not image or not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
                    fail(f"无法从状态记录确认旧版 {group}/{name} 的原镜像。")
                images[name] = image
            result[group] = images
        return result

    def pin_source_images(self, source_images):
        ids = sorted({image for group in source_images.values() for image in group.values()})
        pins = {f"jianmen-migration-source:{image.split(':', 1)[1]}": image for image in ids}
        for tag, current in image_inventory(pins).items():
            image = pins[tag]
            if current == image:
                continue
            if current:
                fail(f"旧版镜像保留标签 {tag} 指向了其他镜像。")
            run(["docker", "image", "tag", image, tag], f"保留旧版镜像 {image}")

    def verify_source_images(self, source_images, *, require_running=False):
        for group, images in source_images.items():
            if not images:
                continue
            path = str(self.legacy / SOURCE_COMPOSE_FILES[group])
            saved = self.state["source"][group]
            project = saved[next(iter(images))]["project"]
            current = {}
            for name, state, namespace, service, config in docker_rows():
                if namespace != project or service not in images:
                    continue
                if source_compose_file(config) != path or service in current:
                    fail(f"无法唯一确认旧版 {group}/{service} 的容器归属。")
                if require_running and state != "running":
                    fail(f"旧版 {group}/{service} 未恢复运行。")
                current[service] = name
            if require_running and current.keys() != images.keys():
                fail(f"部分旧版 {group} 容器未恢复。")
            if current:
                expected = {container: images[service] for service, container in current.items()}
                containers = json.loads(run(["docker", "inspect", "--type", "container", *expected],
                                            f"核对旧版 {group} 容器的原镜像"))
                for container in containers:
                    name = container["Name"].lstrip("/")
                    if container["Image"] != expected[name]:
                        fail(f"旧版容器 {name} 镜像与迁移前不一致，预期 {expected[name]}。")

    def verify_managed_mysql_image(self, source_images):
        if self.state["units"]["ry-mysql.service"]["ActiveState"] != "active":
            return
        configs = compose_config(self.legacy / SOURCE_COMPOSE_FILES["mysql"])["services"]
        for service, image in source_images["mysql"].items():
            reference = configs[service]["image"]
            if image_inventory([reference])[reference] != image:
                fail(f"systemd 托管的 {service} 需先恢复原镜像标签：docker tag {image} {reference}")

    def target_compose(self):
        overlay = self.target / OVERLAY
        return compose_config(self.target / "docker-compose.yml", self.target / ".env",
                              overlay if overlay.is_file() else None)

    def prepare_model_overlay(self):
        overlay = network_overlay(self.state.get("model_network_routes", []), self.target_compose())
        if not overlay["services"]:
            return None
        target_overlay = self.target / OVERLAY
        if target_overlay.exists() or target_overlay.is_symlink():
            fail(f"新版目录已有 {OVERLAY}，无法安全写入模型网络配置。")
        launch = self.target / "run.sh"
        original = self.work / "target.run.sh.before"
        script = launch.read_text(encoding="utf-8")
        patched_run_script(script)
        shutil.copy2(launch, original)
        with original.open("rb") as handle:
            os.fsync(handle.fileno())
        path = self.work / OVERLAY
        save_json(path, overlay)
        effective = compose_config(self.target / "docker-compose.yml", self.target / ".env", path)
        validate_stage_template(effective, self.target)
        return path

    def install_model_overlay(self, overlay):
        target_overlay = self.target / OVERLAY
        if target_overlay.exists() or target_overlay.is_symlink():
            fail(f"新版目录在切换前出现了 {OVERLAY}，请核实后回滚。")
        save_json(target_overlay, load_json(overlay))
        launch = self.target / "run.sh"
        script = patched_run_script(launch.read_text(encoding="utf-8"))
        write_run_script(launch, script.encode("utf-8"), stat.S_IMODE(launch.stat().st_mode))

    def restore_model_overlay(self):
        backup = self.work / "target.run.sh.before"
        if not backup.is_file():
            return
        launch = self.target / "run.sh"
        original = backup.read_bytes()
        overlay = self.target / OVERLAY
        if overlay.is_symlink() or (overlay.exists() and (self.work / OVERLAY).read_bytes() != overlay.read_bytes()):
            fail(f"新版 {OVERLAY} 已被修改，请先核实网络配置再续跑回滚。")
        if launch.read_bytes() != original:
            if launch.read_text(encoding="utf-8") != patched_run_script(original.decode("utf-8")):
                fail("新版 run.sh 已被修改，请先核实启动脚本再续跑回滚。")
            write_run_script(launch, original, stat.S_IMODE(backup.stat().st_mode))
        if overlay.is_file():
            overlay.unlink()
            sync_dir(self.target)

    def migrate(self):
        initial_password = self.initialize() if self.state is None else None
        if self.state["phase"] in ("accepted", "rolled_back", "rolling_back"):
            fail("当前迁移已验收或进入回滚，请查询状态或使用新状态目录。")
        if self.state["phase"] == "awaiting_acceptance":
            self.accept()
            return
        if self.state["cutover_started"]:
            fail("当前迁移已开始切换。请先执行回滚并重新开立迁移。")
        if "target_seed" not in self.state:
            fail("当前状态由旧版脚本创建。请回滚后启动并激活新版，再用新状态目录迁移。")
        self.port = self.state["preview_port"]
        self.preview_host = self.state.get("preview_host", LOCALHOST)
        if ((self.requested_port is not None and self.requested_port != self.port)
                or (self.requested_host is not None and self.requested_host != self.preview_host)):
            fail(f"本次迁移的隔离验收地址固定为 http://{self.preview_host}:{self.port}。")
        self.validate_config()
        source_images = self.source_image_ids()
        self.pin_source_images(source_images)
        if self.state["phase"] in ("validation_pending", "accounts_pending", "candidate_ready"):
            section("恢复候选校验与验收")
            self.assert_source_stopped()
            stage = self.resume_stage()
            if self.state["phase"] != "candidate_ready":
                print("使用已有的 4.16 候选继续校验和导入。", flush=True)
                stage.finish(self, initial_password)
            self.cutover(stage)
            return
        if self.state["phase"] == "stopping":
            section("停止新旧服务")
            self.verify_source_images(source_images, require_running=False)
            self.stop_initialized_target()
            self.quiesce()
        section("源数据冷备")
        self.ensure_backup()
        available = shutil.disk_usage(self.work).free
        required = self.state["source_bytes"] * 3 + GIB
        if available < required:
            fail(f"可用空间不足以建立候选，需 {byte_count(required)}，可用 {byte_count(available)}。"
                 "请核对保留的候选目录及可用空间。")
        previous = self.state["attempt"]
        if previous:
            previous_path = self.work / previous
            confirm("重试", "上次候选数据将保留供检查。重试会从已验证的冷备创建独立候选。")
            if (previous_path / "compose.json").is_file():
                Stage(previous_path).quiet_shutdown()
        section("建立隔离候选")
        if initial_password is None:
            initial_password = read_initial_password()
        attempt = "jm-" + secrets.token_hex(6)
        self.update(attempt=attempt)
        stage = create_stage(self, self.work / attempt)
        stage.prepare(self, initial_password)
        self.cutover(stage)

    def resume_stage(self):
        if capture_files(source_files(self.legacy)) != self.state["source_files"]:
            fail("旧版部署配置已变化，无法安全续跑。")
        attempt = self.state["attempt"]
        if not isinstance(attempt, str) or not re.fullmatch(r"jm-[a-f0-9]{12}", attempt):
            fail("无法确认候选目录，请检查迁移状态。")
        path = self.work / attempt
        checkpoint = self.state.get("candidate_checkpoint")
        if checkpoint:
            if checkpoint != candidate_checkpoint(path):
                fail("候选配置、校验基线或数据挂载目录已变化，无法安全续跑。")
        elif self.state["phase"] != "candidate_ready":
            fail("缺少候选检查点，无法安全续跑。")
        if any(row[4] != str(path / "compose.json") for row in docker_rows() if row[2] == attempt):
            fail("候选项目名被其他 Compose 配置占用。")
        old = compose_config(self.legacy / "docker-compose.yml")
        mysql = compose_config(self.legacy / "ry/docker-compose-mysql.yml")["services"]["mysql"]
        environment = self.target_compose()["services"]["glowlink-app"]["environment"]
        stage = Stage(path, self.port, stage_config(old, mysql, environment), host=self.preview_host)
        if self.state["phase"] == "validation_pending":
            stage.up("source-mongo", "source-pg", "source-aiproxy-pg",
                     "source-fastgpt-minio", "source-mysql")
            stage.wait_mongo("source-mongo", stage.config["old_mongo"])
            stage.wait_pg("source-pg")
            stage.wait_pg("source-aiproxy-pg")
        elif self.state["phase"] == "accounts_pending":
            stage.up("source-mysql")
        stage.start_validation_gateway()
        stage.connect_model_networks(self)
        return stage

    def cutover(self, stage):
        workflow_findings = stage.preserve_workflow_settings()
        stage.reconcile_dataset_models(self.state.get("text_model_aliases", {}))
        stage.restore_resource_owners()
        stage.remove_legacy_team_balance()
        if self.state.get("convert_html_tables"):
            section("知识库表格转换")
            stage.convert_dataset_tables()
        old = compose_config(self.legacy / SOURCE_COMPOSE_FILES["fastgpt"])
        mysql = compose_config(self.legacy / SOURCE_COMPOSE_FILES["mysql"])
        old["services"].update(mysql["services"])
        report, findings = stage.check_compatibility(old, self.state.get("legacy_origins", []))
        overlay = self.prepare_model_overlay()
        section("隔离候选验收")
        message(f"http://{self.preview_host}:{self.port}", "验收地址")
        print(f"账号对照表：{stage.path / 'accounts.csv'}（权限 0600）。", flush=True)
        workflow_review = (f"请先核对 {workflow_findings} 处工作流设置差异。"
                           if workflow_findings else "")
        confirm("切换", "请先检查隔离环境中的 root 和迁移用户登录、部门、原文件下载、"
                f"模型调用、知识库检索及代表性工作流。请核对体检的 {findings} 项发现：{report}。"
                f"{workflow_review}确认后将停止候选并启动正式 Glowlink。",
                default_continue=False)
        section("正式切换")
        self.assert_source_stopped()
        self.validate_config()
        verify_copy(self.legacy / "data", self.backup / "fastgpt")
        verify_copy(self.legacy / "ry/data", self.backup / "mysql")
        self.assert_source_stopped()
        stage.quiet_shutdown()
        if self.target_containers():
            fail("新版 Compose 项目已有容器，请先核实目标部署。")
        candidate = stage.path / "data"
        target_data = self.target / "data"
        if directory_identity(target_data) != self.state["target_seed"]:
            fail("新版初始数据目录已变化，拒绝切换。")
        if self.target_seed_backup.exists() or self.target_seed_backup.is_symlink():
            fail("新版初始数据备份路径已存在，拒绝覆盖。")
        backup_env = self.work / "target.env.before"
        with backup_env.open("wb") as out:
            out.write((self.target / ".env").read_bytes())
            out.flush()
            os.fsync(out.fileno())
        with timed_task(f"持久化候选数据 {stage.path.name}"):
            run(["sync", "-f", str(candidate)], "写入文件系统", timeout=3600)
        self.update(cutover_started=True, phase="cutting_over")
        if overlay:
            self.install_model_overlay(overlay)
        target_data.rename(self.target_seed_backup)
        sync_dir(self.target)
        sync_dir(self.work)
        candidate.rename(target_data)
        sync_dir(self.target)
        sync_dir(stage.path)
        discard_pending_input()
        launch = subprocess.run(["bash", "run.sh", "up"], cwd=str(self.target), check=False)
        if launch.returncode:
            fail("正式 Glowlink 启动失败。请执行 rollback。")
        self.update(phase="awaiting_acceptance")
        self.accept()

    def accept(self):
        section("正式环境验收")
        host, port = gateway_endpoint(self.target_compose())
        route = LICENSE_STATUS_ROUTE
        wait_http(port, route, 480, host=host)
        response = json.loads(endpoint(port, route, host=host))
        if response.get("code") != 200 or not response["data"]["status"]["isValid"]:
            fail("正式 Glowlink 已启动，但授权尚未生效。请确认授权后重新运行 migrate 验收。")
        from migration_compat import probe_endpoints
        running = {row["service"]: row["container"] for row in self.target_containers() if row["state"] == "running"}
        for caller in CALLERS:
            endpoints = {(row["host"], row["port"]) for row in self.state.get("model_network_routes", [])
                         if row.get("network") and row["caller"] == caller}
            if endpoints and (caller not in running or "glowlink-app" not in running):
                fail(f"正式容器 {caller} 或 glowlink-app 未运行，无法校验模型网络。")
            for probe in probe_endpoints(running.__getitem__, caller, endpoints):
                if probe["tcp"] != "reachable":
                    fail(f"正式 {caller} 无法访问 {probe['host']}:{probe['port']}（{probe['error']}）。"
                         "请核对模型服务和 Docker 网络后续跑验收。")
            if endpoints:
                message(f"正式 {caller} 已通过 {len(endpoints)} 个 Docker 模型地址的 DNS/TCP 检查。", "完成")
        confirm("验收", "请在正式地址复核运行和权限。验收后冷备继续保留，仍可执行回滚。",
                default_continue=False)
        self.update(phase="accepted")
        print(f"迁移完成。状态目录：{self.work}", flush=True)

    def rollback(self):
        if self.state is None:
            fail("该状态目录没有迁移记录。")
        section("回滚旧版")
        if self.state["phase"] == "rolled_back":
            self.verify_legacy_dataset_files()
            print("该迁移已回滚，旧版知识库文件引用已检查。", flush=True)
            return
        if capture_files(source_files(self.legacy)) != self.state["source_files"]:
            fail("旧版部署配置有变动。请恢复配置后重试回滚。")
        source_images = self.source_image_ids()
        self.verify_source_images(source_images)
        self.verify_managed_mysql_image(source_images)
        if self.state["phase"] != "rolling_back":
            confirm("回滚", "将停止本次迁移的候选或新版，恢复旧服务的原运行状态及自启动设置。"
                    "新版切换后产生的数据随新版副本保留。", default_continue=False)
            self.update(phase="rolling_back")
        else:
            print("继续已确认的回滚。", flush=True)
        self.pin_source_images(source_images)
        attempt = self.state["attempt"]
        if attempt:
            stage = Stage(self.work / attempt)
            if stage.file.is_file():
                stage.quiet_shutdown()
        if self.state["cutover_started"]:
            self.stop_target()
            self.restore_model_overlay()
            self.restore_target_seed()
            original_env = self.work / "target.env.before"
            if original_env.is_file():
                temporary_env = self.target / ".env.jianmen-rollback"
                temporary_env.write_bytes(original_env.read_bytes())
                os.chmod(temporary_env, 0o600)
                temporary_env.replace(self.target / ".env")
                sync_dir(self.target)
        for group, relative in SOURCE_COMPOSE_FILES.items():
            services = self.state["source"][group]
            wanted = [service for service, row in services.items() if row["state"] == "running"]
            managed = (group == "mysql" and
                       self.state["units"]["ry-mysql.service"]["ActiveState"] == "active")
            if wanted and not managed:
                project = services[wanted[0]]["project"]
                path = self.legacy / relative
                override = self.work / f"source-{group}-images.json"
                save_json(override, {"services": {name: {"image": source_images[group][name]}
                                                  for name in wanted}})
                run(source_compose_args(path, project) + ["-f", str(override), "up", "-d",
                    "--no-deps", "--no-recreate", "--no-build", "--pull", "never", *wanted],
                    f"恢复旧版 {group} 容器", cwd=path.parent, timeout=900)
        for unit in SYSTEMD_UNITS:
            details = self.state["units"][unit]
            enabled = details["UnitFileState"]
            if enabled in ("enabled", "enabled-runtime"):
                flags = ["--runtime"] if enabled == "enabled-runtime" else []
                run(["systemctl", *flags, "enable", unit], f"恢复 {unit} 自启动")
            elif enabled == "disabled" and unit_state(unit)["UnitFileState"] in (
                "enabled", "enabled-runtime"
            ):
                run(["systemctl", "disable", unit], f"恢复 {unit} 的禁用状态")
            if details["ActiveState"] == "active":
                if unit == "ry-mysql.service":
                    self.verify_managed_mysql_image(source_images)
                else:
                    self.verify_source_images(source_images, require_running=True)
                run(["systemctl", "start", unit], f"启动旧服务 {unit}", timeout=240)
        self.verify_source_images(source_images, require_running=True)
        self.restore_manual_ruoyi()
        if self.state["units"]["jianmen-admin.service"]["ActiveState"] == "active":
            capture_manual_ruoyi(self.legacy, self.ruoyi_jar,
                                 self.state["units"]["jianmen-admin.service"])
        rows = docker_rows()
        existing = {row[0] for row in rows}
        for name, policy in self.state["restart_policies"].items():
            if name in existing:
                spec = policy["Name"] or "no"
                if spec == "on-failure" and policy["MaximumRetryCount"]:
                    spec += ":" + str(policy["MaximumRetryCount"])
                run(["docker", "update", "--restart=" + spec, name], f"恢复 {name} 自启策略")
        self.verify_legacy_dataset_files()
        self.update(phase="rolled_back")
        print("旧版已恢复。原冷备及候选数据已保留。", flush=True)

    def verify_legacy_dataset_files(self):
        services = self.state["source"]["fastgpt"]
        mongo = services.get("mongo", {})
        if mongo.get("state") != "running":
            return
        compose_file = self.legacy / "docker-compose.yml"
        container = mongo["container"]
        expected = [container, "running", mongo["project"], "mongo", str(compose_file)]
        if not any(row[:4] == expected[:4] and source_compose_file(row[4]) == expected[4]
                   for row in docker_rows()):
            fail("无法确认正在运行的旧版 MongoDB，未检查知识库文件。")
        app = compose_config(compose_file)["services"]["fastgpt"]
        database = db_name(app["environment"]["MONGODB_URI"])

        def query(**parameters):
            output = run(["docker", "exec", "-i", container, "sh", "-ec",
                          MONGO_SCRIPT_CLI, "mongo", database], "检查旧知识库文件引用",
                         stdin=dataset_file_reference_js(**parameters), timeout=1800)
            return json.loads(output.strip().splitlines()[-1])

        plan = query(forward=False)
        if not (plan["changes"] or plan["issues"]):
            return
        report = self.work / f"rollback-dataset-files-{secrets.token_hex(4)}.json"
        save_json(report, plan)
        if plan["issues"]:
            fail(f"旧版有无法安全恢复的知识库文件引用，请检查报告 {report}。")
        confirm("恢复引用", f"已核对 {len(plan['changes'])} 个旧知识库文件的历史映射与 GridFS 原文件。"
                f"确认恢复旧版可读的文件引用。变更记录：{report}。", default_continue=False)
        query(changes=plan["changes"])
        verified = query(forward=False)
        if verified["changes"] or verified["issues"]:
            fail("旧版知识库文件引用未通过复核，请检查后重试 rollback。")
        print(f"已恢复并复核 {len(plan['changes'])} 个旧知识库文件引用。", flush=True)

    def restore_target_seed(self):
        live_data = self.target / "data"
        seed = self.state.get("target_seed")
        if live_data.is_symlink():
            fail("发现新版 data 为符号链接，请人工检查。")
        if seed and live_data.is_dir() and directory_identity(live_data) == seed:
            return  # Cutover stopped before moving the seed, or a retry already restored it.
        if seed and directory_identity(self.target_seed_backup) != seed:
            fail("无法确认新版初始数据备份，拒绝移动当前数据。")
        if live_data.exists():
            archived = self.work / ("rolled-back-data-" + secrets.token_hex(4))
            live_data.rename(archived)
            sync_dir(self.target)
            sync_dir(self.work)
        if seed:
            self.target_seed_backup.rename(live_data)
            sync_dir(self.target)
            sync_dir(self.work)

    def restore_manual_ruoyi(self):
        manual = self.state["manual_ruoyi"]
        if not manual:
            return
        running = ruoyi_processes(self.legacy, self.ruoyi_jar)
        if running:
            if len(running) != 1 or next(iter(running.values())) != self.ruoyi_jar:
                fail("回滚时检测到其他若依进程，请核对运行实例。")
            return
        mysql = self.state["source"]["mysql"]["mysql"]["container"]
        database = compose_config(self.legacy / "ry/docker-compose-mysql.yml")["services"]["mysql"]
        database = database.get("environment", {}).get("MYSQL_DATABASE") or "ry"
        until = time.monotonic() + 120
        while True:
            try:
                run(["docker", "exec", "-i", mysql, "sh", "-ec", MYSQL_CLI, "mysql", database],
                    "等待旧版 MySQL", stdin="SELECT 1;", timeout=10)
                break
            except PreflightError:
                if time.monotonic() >= until:
                    fail("旧版 MySQL 未就绪，暂无法恢复手工启动的若依。")
                time.sleep(2)

        def restore_identity():
            os.setgroups(manual["groups"])
            os.setgid(manual["gid"])
            os.setuid(manual["uid"])

        with (self.work / "ruoyi-rollback.log").open("ab") as log:
            process = subprocess.Popen(
                manual["argv"], executable=manual["exe"], cwd=manual["cwd"], env=manual["env"],
                stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True,
                preexec_fn=restore_identity,
            )
        time.sleep(5)
        if (process.poll() is not None
                or ruoyi_processes(self.legacy, self.ruoyi_jar).get(process.pid) != self.ruoyi_jar):
            fail("手工启动的若依未恢复，请查看 ruoyi-rollback.log。")


def check_preview_ports(port, host):
    for address in dict.fromkeys((LOCALHOST, host)):
        try:
            with socket.socket() as sock:
                sock.bind((address, port))
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                fail(f"验收端口已占用：{address}:{port}。")
            if exc.errno == errno.EADDRNOTAVAIL:
                fail(f"验收地址不属于本机：{address}。")
            fail(f"无法绑定验收端口 {address}:{port}（{exc.strerror or type(exc).__name__}）。")


def wait_http(port, route, timeout, *, host=LOCALHOST):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            endpoint(port, route, timeout=5, host=host)
            return
        except (OSError, urllib.error.URLError):
            time.sleep(3)
    fail(f"等待 HTTP 服务 {route} 就绪超时。")


def runtime_value(value):
    return value.replace("$$", "$")


def compose_value(value):
    return value.replace("$", "$$")


def minio_url(host, user, password):
    return "http://{}:{}@{}:9000".format(
        urllib.parse.quote(runtime_value(user), safe=""),
        urllib.parse.quote(runtime_value(password), safe=""), host,
    )


def listen(port, container_port, *, host=LOCALHOST):
    return [{"host_ip": host, "published": str(port), "target": container_port,
             "protocol": "tcp", "mode": "ingress"}]


def configure_preview_urls(env, host, port):
    public = f"http://{host}:{port}"
    for key in ("FE_DOMAIN", "FILE_DOMAIN", "STORAGE_EXTERNAL_ENDPOINT",
                "AGENT_SANDBOX_PREVIEW_PROXY_URL"):
        if key in env:
            env[key] = public
    if "AGENT_SANDBOX_PROXY_URL" in env:
        env["AGENT_SANDBOX_PROXY_URL"] = f"ws://{host}:{port}"
    if "MINIO_BROWSER_REDIRECT_URL" in env:
        env["MINIO_BROWSER_REDIRECT_URL"] = public + "/minio-console/"


def candidate_checkpoint(path):
    files = [path / name for name in ("compose.json", "legacy-config.json", "source-resources.json")]
    hashes = capture_files(files)
    if len(hashes) != len(files):
        fail("候选缺少 Compose、旧版配置或校验基线。")
    roots = (path / "data", path / "source")
    mounts = {Path(mount["source"]) for service in load_json(files[0])["services"].values()
              for mount in service.get("volumes", []) if mount.get("type") == "bind"
              and any(root in Path(mount["source"]).parents or root == Path(mount["source"])
                      for root in roots)}
    return {"files": hashes, "directories": {str(item): directory_identity(item)
                                            for item in mounts | set(roots)}}


def create_stage(migration, path, *, from_backup=True):
    """Build a standalone Compose with isolated networks and candidate-only write mounts."""
    check_preview_ports(migration.port, migration.preview_host)
    legacy, target = migration.legacy, migration.target
    old = compose_config(legacy / "docker-compose.yml")
    mysql = compose_config(legacy / "ry/docker-compose-mysql.yml")["services"]["mysql"]
    new = compose_config(target / "docker-compose.yml", target / ".env")
    validate_stage_template(new, target)
    services = new["services"]
    new["name"] = path.name
    external = {key for key, config in new["networks"].items() if config.get("external")}
    for service in services.values():
        for key in external:
            service.get("networks", {}).pop(key, None)
    for key in external:
        del new["networks"][key]
    for net in new["networks"].values():
        net["name"] = path.name + "_" + net["name"]
    for config in new.get("configs", {}).values():
        if "name" in config:
            config["name"] = path.name + "_" + config["name"]
    for service in services.values():
        service.pop("container_name", None)
        service.pop("ports", None)
        service["restart"] = "no"
        for mount in service.get("volumes", []):
            source = Path(mount["source"]).resolve()
            if source == target / "data" or target / "data" in source.parents:
                mount["source"] = str(path / source.relative_to(target))
    app = services["glowlink-app"]
    prod_env = app["environment"].copy()
    gateway = services["glowlink-gateway"]
    gateway["ports"] = listen(migration.port, 80, host=migration.preview_host)
    gateway["environment"]["GLOWLINK_PORT"] = str(migration.port)
    for service in services.values():
        configure_preview_urls(service.get("environment", {}), migration.preview_host, migration.port)
    app["environment"]["AUTH_COOKIE_SECURE"] = "false"
    # Isolate sandbox volumes created through the shared Docker socket.
    prefix = path.name + "-session"
    app["environment"]["AGENT_SANDBOX_OPENSANDBOX_VOLUME_NAME_PREFIX"] = prefix
    services["glowlink-volume-manager"]["environment"]["VM_VOLUME_NAME_PREFIX"] = prefix

    path.mkdir(mode=0o700)
    if from_backup:
        for name in ("fastgpt", "mysql"):
            snapshot_copy(migration.backup / name, path / "source" / name)
    for service in services.values():
        for mount in service.get("volumes", []):
            source = Path(mount["source"])
            if source == path / "data" or path / "data" in source.parents:
                source.mkdir(mode=0o755, parents=True, exist_ok=True)
                if source.name == "agent-dependencies":
                    source.chmod(0o755)
                if source.name == "glowlink-code-repos":
                    os.chown(str(source), 1001, 1001)
    roots = {"mysql": legacy / "ry/data"}
    roots.update({name: legacy / "data" for name in ("mongo", "pg", "aiproxy_pg", "fastgpt-minio")})
    originals = dict(old["services"], mysql=mysql)
    source_images = migration.source_image_ids()
    new["networks"]["source"] = {"name": path.name + "_source", "internal": True}
    for name, root in roots.items():
        original = originals[name]
        data_dir = Path(migration.state["source_mounts"][name])
        mount = next((m for m in original["volumes"]
                      if m["type"] == "bind" and Path(m["source"]).resolve() == data_dir), None)
        if not mount:
            fail(f"旧版 {name} 挂载在预检后已发生变化。")
        relative = data_dir.relative_to(root)
        source_group = "mysql" if name == "mysql" else "fastgpt"
        clone = path / "source" / source_group / relative
        clone.mkdir(parents=True, exist_ok=True)
        service = {k: original[k] for k in ("environment", "command", "entrypoint")
                   if original.get(k) is not None}
        service.update({
            "image": source_images[source_group][name],
            "volumes": [{"type": "bind", "source": str(clone), "target": mount["target"]}],
            "networks": {"source": {"aliases": sorted({name, original.get("container_name", name)})}},
            "restart": "no",
        })
        if name == "fastgpt-minio":
            service["networks"]["data"] = {}
        services["source-" + name.replace("_", "-")] = service

    legacy_app = old["services"]["fastgpt"]["environment"]
    bridge_env = app["environment"].copy()
    configure_preview_urls(bridge_env, LOCALHOST, migration.port)
    bridge_env["ROOT_KEY"] = legacy_app["ROOT_KEY"]
    bridge_env["AES256_SECRET_KEY"] = legacy_app["AES256_SECRET_KEY"]
    bridge_env["SYNC_INDEX"] = "false"
    bridge_env["LOG_ENABLE_CONSOLE"] = "true"
    bridge_env["LOG_CONSOLE_LEVEL"] = "info"
    bridge_env["CHAT_FILE_EXPIRE_TIME"] = legacy_app.get("CHAT_FILE_EXPIRE_TIME", "7")
    bridge_env["SANDBOX_URL"] = "http://bridge-sandbox:3000"
    bridge_env["PLUGIN_BASE_URL"] = "http://bridge-plugin:3000"
    bridge_env["AIPROXY_API_ENDPOINT"] = "http://bridge-aiproxy:3000"
    config_path = path / "legacy-config.json"
    config_path.write_bytes((legacy / "config.json").read_bytes())
    config_path.chmod(0o444)
    services["bridge-414"] = {
        "image": BRIDGE_IMAGES[0], "restart": "no",
        "networks": {key: {} for key in app["networks"]},
        "environment": bridge_env,
        "volumes": [{"type": "bind", "source": str(config_path),
                     "target": "/app/data/config.json", "read_only": True}],
        "ports": listen(migration.port, 3000),
    }
    services["bridge-sandbox"] = {
        "image": "jianmen-sandbox:v4.14.8", "restart": "no",
        "networks": {"codesandbox": {}},
    }
    plugin_env = services["glowlink-plugin"]["environment"].copy()
    plugin_env["FASTGPT_BASE_URL"] = "http://bridge-414:3000"
    plugin_env["PORT"] = "3000"
    services["bridge-plugin"] = {
        "image": "jianmen-plugin:v0.5.4", "restart": "no",
        "networks": {key: {} for key in services["glowlink-plugin"]["networks"]},
        "environment": plugin_env,
    }
    services["bridge-aiproxy"] = dict(services["glowlink-aiproxy"], image="aiproxy:v0.3.5")
    services["bridge-415"] = dict(app, image=BRIDGE_IMAGES[1],
                                 ports=listen(migration.port, 3000))
    services["bridge-415"]["environment"] = dict(
        app["environment"], ROOT_KEY=legacy_app["ROOT_KEY"],
        AES256_SECRET_KEY=legacy_app["AES256_SECRET_KEY"], SYNC_INDEX="false",
    )
    configure_preview_urls(services["bridge-415"]["environment"], LOCALHOST, migration.port)
    services["bridge-415"].pop("depends_on", None)
    services["bridge-415"]["networks"] = {
        key: {"aliases": ["glowlink-app"]} for key in app["networks"]
    }
    source_minio = services["source-fastgpt-minio"]["environment"]
    target_minio = services["glowlink-minio"]["environment"]
    source_minio["MC_HOST_origin"] = compose_value(minio_url(
        "127.0.0.1", source_minio["MINIO_ROOT_USER"], source_minio["MINIO_ROOT_PASSWORD"]))
    source_minio["MC_HOST_candidate"] = compose_value(minio_url(
        "glowlink-minio", target_minio["MINIO_ROOT_USER"], target_minio["MINIO_ROOT_PASSWORD"]))
    save_json(path / "compose.json", new)
    return Stage(path, migration.port, stage_config(old, mysql, prod_env))


def stage_config(old, mysql, prod_env):
    legacy_app = old["services"]["fastgpt"]["environment"]
    return {
        "old_mongo": db_name(legacy_app["MONGODB_URI"]),
        "new_mongo": db_name(prod_env["MONGODB_URI"]),
        "mysql": mysql.get("environment", {}).get("MYSQL_DATABASE", "ry") or "ry",
        "old_root_key": runtime_value(legacy_app["ROOT_KEY"]),
        "new_root_key": runtime_value(prod_env["ROOT_KEY"]),
        "new_root_password": runtime_value(prod_env["DEFAULT_ROOT_PSW"]),
        "old_aes": runtime_value(legacy_app["AES256_SECRET_KEY"]),
        "new_aes": runtime_value(prod_env["AES256_SECRET_KEY"]),
        "public_bucket": runtime_value(prod_env["STORAGE_PUBLIC_BUCKET"]),
        "private_bucket": runtime_value(prod_env["STORAGE_PRIVATE_BUCKET"]),
        "plugin_bucket": old["services"].get("fastgpt-plugin", {}).get("environment", {}).get(
            "MINIO_BUCKET"),
    }


class Stage:
    def __init__(self, path, port=None, config=None, *, host=LOCALHOST):
        self.path = path
        self.file = path / "compose.json"
        self.port = port
        self.host = host
        self.config = config
        self.model_routes = []
        self.prefix = ["docker", "compose", "--env-file", "/dev/null", "-f", str(self.file),
                       "--project-directory", str(path), "-p", path.name]

    def compose(self, *args, timeout=600):
        return run(self.prefix + list(args), f"候选 {self.path.name} Compose {args[0]}",
                   cwd=self.path, timeout=timeout)

    def up(self, *services, dependencies=False):
        flags = [] if dependencies else ["--no-deps"]
        self.compose("up", "-d", "--pull", "never", *flags, *services, timeout=900)

    def stop(self, *services, grace=120):
        self.compose("stop", "--timeout", str(grace), *services, timeout=900)

    def quiet_shutdown(self):
        mongo_services = {"glowlink-mongo", "source-mongo"}
        storage = {"glowlink-vector", "glowlink-aiproxy-pg", "glowlink-minio", "glowlink-redis",
                   "source-pg", "source-aiproxy-pg", "source-fastgpt-minio", "source-mysql"}
        rows = [row for row in docker_rows() if row[2] == self.path.name]
        if any(row[4] != str(self.file) for row in rows):
            fail("候选项目与 Compose 记录不一致，拒绝停止其他部署。")
        if any(row[1] not in ("running", "created", "exited", "dead") for row in rows):
            fail("候选中有暂停或重启中的容器，请先处理其状态。")
        running = {row[3]: row[0] for row in rows if row[1] == "running"}
        container_stop([name for service, name in running.items()
                        if service not in mongo_services | storage], storage=False)
        for service in sorted(mongo_services & running.keys()):
            stop_mongo(running[service])
        container_stop([name for service, name in running.items() if service in storage])
        self.compose("down", "--timeout", "120", timeout=900)

    def cid(self, service):
        try:
            container = self.compose("ps", "-q", service).strip()
        except PreflightError as exc:
            fail(f"查询候选服务 {service} 容器失败。{exc}")
        if not re.fullmatch(r"[a-f0-9]{12,64}", container):
            fail(f"候选 {self.path.name} 的服务 {service} 未运行。")
        return container

    def exec_args(self, service, *args):
        return ["docker", "exec", "-i", self.cid(service), *args]

    def exec(self, service, *args, stdin=None, timeout=90, operation=None, progress=False):
        command = self.exec_args(service, *args)
        label = f"{operation or '候选数据操作'}（服务 {service}，容器 {command[3][:12]}）"
        if progress:
            with timed_task(label):
                return run(command, label, stdin=stdin, timeout=timeout)
        return run(command, label, stdin=stdin, timeout=timeout)

    def mongo(self, service, name, javascript, *, timeout=240, operation=None, progress=False):
        output = self.exec(service, "sh", "-ec", MONGO_CLI + ' --eval "$2"',
                           "mongo", name, javascript, timeout=timeout, operation=operation, progress=progress)
        try:
            return json.loads(output.strip().splitlines()[-1])
        except (IndexError, ValueError):
            fail(f"{operation or '读取候选 MongoDB'}（服务 {service}）返回的结果格式无效。")

    def dataset_file_refs(self, service, database, **parameters):
        output = self.exec(service, "sh", "-ec", MONGO_SCRIPT_CLI, "mongo", database,
                           stdin=dataset_file_reference_js(**parameters), timeout=1800,
                           operation="检查知识库文件引用", progress=True)
        return json.loads(output.strip().splitlines()[-1])

    def wait(self, name, callback, timeout=300):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                if callback():
                    return
            except (PreflightError, ValueError, IndexError):
                pass
            time.sleep(3)
        fail(f"等待候选 {name} 就绪超时。可检查 {self.file} 所属容器日志。")

    def wait_mongo(self, service, database):
        self.wait(service, lambda: self.mongo(
            service, database, "print(JSON.stringify(db.isMaster().ismaster===true))",
        ))

    def wait_pg(self, service):
        self.wait(service, lambda: self.exec(
            service, "sh", "-ec",
            PG_CMD + 'exec psql -X -w -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SELECT 1"',
            timeout=15,
        ).strip() == "1")

    def copy_archive(self, source, dest, archive, dump, restore):
        filename = self.path / archive
        log_path = self.path / (archive + ".log")
        export = self.exec_args(source, *dump)
        with filename.open("wb") as out, log_path.open("wb") as log:
            label = f"导出 {archive}（服务 {source}，容器 {export[3][:12]}，日志 {log_path}）"
            with timed_task(label, measure=lambda: f"已生成 {byte_count(filename.stat().st_size)}"):
                checked_process(export, stdout=out, stderr=log, timeout=14400)
                if filename.stat().st_size == 0:
                    fail("导出文件为空。")
        total = filename.stat().st_size
        import_ = self.exec_args(dest, *restore)
        with filename.open("rb") as inp, log_path.open("ab") as log:
            def imported_input():
                consumed = os.lseek(inp.fileno(), 0, os.SEEK_CUR)
                return f"已读取输入 {byte_count(consumed)} / {byte_count(total)}"

            label = f"导入 {archive}（服务 {dest}，容器 {import_[3][:12]}，日志 {log_path}）"
            with timed_task(label, measure=imported_input):
                checked_process(import_, stdin=inp, stdout=log, stderr=log, timeout=14400)

    def restore_stores(self):
        self.wait_mongo("source-mongo", self.config["old_mongo"])
        self.wait_mongo("glowlink-mongo", self.config["new_mongo"])
        mongo_auth = (' -u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD"'
                      ' --authenticationDatabase admin')
        self.copy_archive(
            "source-mongo", "glowlink-mongo", "mongo.archive.gz",
            ["sh", "-ec", "exec mongodump --archive --gzip" + mongo_auth + ' --db "$1"',
             "mongodump", self.config["old_mongo"]],
            ["sh", "-ec", "exec mongorestore --archive --gzip --stopOnError" + mongo_auth +
             ' --nsInclude "$1.*" --nsFrom "$1.*" --nsTo "$2.*"',
             "mongorestore", self.config["old_mongo"], self.config["new_mongo"]],
        )
        for source, dest in (("source-pg", "glowlink-vector"),
                             ("source-aiproxy-pg", "glowlink-aiproxy-pg")):
            self.wait_pg(source)
            self.wait_pg(dest)
            self.copy_archive(
                source, dest, dest + ".dump",
                ["sh", "-ec", PG_CMD + 'exec pg_dump -Fc --no-owner --no-privileges'
                 ' -w -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
                ["sh", "-ec", PG_CMD + 'exec pg_restore --exit-on-error --single-transaction'
                 ' --no-owner --no-privileges -w -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
            )
        self.copy_objects()

    def mc(self, *args, timeout=900, operation=None, progress=False):
        return self.exec("source-fastgpt-minio", "mc", "--json", *args, timeout=timeout,
                         operation=operation, progress=progress)

    def object_manifest(self, alias, bucket):
        output = self.mc("ls", "--recursive", f"{alias}/{bucket}",
                         operation=f"读取对象清单 {alias}/{bucket}", progress=True)
        objects = {}
        for line in output.splitlines():
            item = json.loads(line)
            if item.get("status") != "success" or item.get("type") != "file":
                fail(f"对象存储 {alias}/{bucket} 返回了不可验证的清单。")
            objects[item["key"]] = item["size"]
        return objects

    def copy_objects(self):
        self.wait("旧对象存储", lambda: self.mc("ready", "origin", timeout=20) != "", 240)
        self.wait("新版对象存储", lambda: self.mc("ready", "candidate", timeout=20) != "", 240)
        public, private = self.config["public_bucket"], self.config["private_bucket"]
        if public == private:
            fail("目标公有桶与私有桶相同。")
        for bucket in (public, private):
            self.mc("mb", "--ignore-existing", "candidate/" + bucket)
        mapping = {"glowlink-private": private, "fastgpt-private": private,
                   "glowlink-public": public, "fastgpt-public": public}
        if self.config["plugin_bucket"]:
            mapping[self.config["plugin_bucket"]] = public
        mapped = {public: {}, private: {}}
        for line in self.mc("ls", "origin").splitlines():
            item = json.loads(line)
            bucket = item["key"].rstrip("/")
            if item.get("status") != "success" or bucket not in mapping:
                fail("发现未确认映射的旧对象存储桶。请检查实际桶与预期公私属性。")
            target = mapping[bucket]
            source_items = self.object_manifest("origin", bucket)
            if set(source_items) & set(mapped[target]):
                fail("多个旧桶含同名对象，拒绝覆盖。")
            if source_items:
                self.mc("mirror", "origin/" + bucket, "candidate/" + target, timeout=14400,
                        operation=f"复制对象桶 {bucket} → {target}（共 {len(source_items)} 个对象）",
                        progress=True)
            mapped[target].update(source_items)
        for bucket, expected in mapped.items():
            if self.object_manifest("candidate", bucket) != expected:
                fail(f"对象迁移前后键名或大小不一致：{bucket}。")
        save_json(self.path / "object-counts.json", {bucket: len(items) for bucket, items in mapped.items()})

    def api(self, route, data=None, *, key=None, token=None, timeout=120, label=None):
        headers = {}
        if key:
            headers["rootkey"] = key
        if token:
            headers["Cookie"] = "fastgpt_token=" + urllib.parse.quote(token, safe="")
        try:
            output = endpoint(self.port, route, data, headers, timeout, host=self.host)
            response = json.loads(output)
        except urllib.error.HTTPError as exc:
            if label:
                (self.path / (label + ".http-error")).write_bytes(exc.read(1024 * 1024))
            fail(f"候选接口 {route} 调用失败（HTTP {exc.code}）。可查看候选升级报告。")
        except (OSError, ValueError, urllib.error.URLError):
            fail(f"候选接口 {route} 调用失败或响应无效。")
        if label:
            save_json(self.path / (label + ".json"), response)
        if not isinstance(response, dict) or response.get("code") != 200:
            fail(f"候选接口 {route} 返回业务错误。可查看候选升级报告。")
        return response.get("data")

    def upgrade(self, route, data, label, *, old_key=False):
        key = self.config["old_root_key" if old_key else "new_root_key"]
        service = ("bridge-414" if route in EARLY_COMMUNITY else "bridge-415") if old_key else "glowlink-app"
        container = self.cid(service)[:12]
        with timed_task(f"执行升级接口 {label}（服务 {service}，容器 {container}）"):
            return self.api("/api/admin/" + route, data, key=key, timeout=7200, label=label)

    def dry_and_apply(self, route, *, old_key=False, body=None, needed=None):
        stem = route.replace("/", "-")
        args = dict(body or {})
        preview = self.upgrade(route, dict(args, dryRun=True), stem + "-preview", old_key=old_key)
        show_upgrade_preview(stem, preview, self.path / (stem + "-preview.json"))
        assert_upgrade_result(preview, route)
        if needed is not None and not needed(preview):
            return preview
        message(f"{stem} 预检通过，继续更新候选。", "完成")
        result = self.upgrade(route, dict(args, dryRun=False), stem + "-apply", old_key=old_key)
        assert_upgrade_result(result, route)
        return result

    def resource_state(self, service, database):
        return self.mongo(service, database, """
const root=db.users.findOne({username:'root'}, {_id:1});
const member=root && db.team_members.findOne({userId:root._id, role:'owner'});
if (!root || !member || db.users.countDocuments({}) !== 1 || db.teams.countDocuments({}) !== 1) {
    throw Error('Expected one root and one owned team');
}
const totals = {};
for (const n of ['datasets', 'dataset_collections', 'dataset_datas', 'dataset_data_texts',
                 'apps','app_versions','team_members','team_group_members']) {
    totals[n] = db.getCollection(n).countDocuments({});
}
totals.rootId = root._id.valueOf();
totals.memberId = member._id.valueOf();
totals.teamId = member.teamId.valueOf();
totals.appIds = db.apps.find({type:{$nin:['folder','toolFolder']}}, {_id:1})
    .sort({_id:1}).map(x=>x._id.valueOf());
totals.datasetIds = db.datasets.find({}, {_id:1}).sort({_id:1}).map(x=>x._id.valueOf());
totals.vectorModels = db.datasets.find({type:{$ne:'folder'},vectorModel:{$type:'string'}},
    {name:1,vectorModel:1}).sort({_id:1}).map(x=>({id:x._id.valueOf(), name:x.name, model:x.vectorModel}));
totals.legacyModels = db.system_models.countDocuments({});
totals.v1 = db.apps.countDocuments({type:{$in:['simple','advanced']},version:{$ne:'v2'}});
totals.customSystemTools = db.app_system_plugins.countDocuments({});
totals.gridfsRefs = db.dataset_collections.countDocuments({
    type:'file', fileId:{$regex:/^[0-9a-f]{24}$/i}
})+db.dataset_collections.countDocuments({type:'file',fileId:{$type:'objectId'}});
totals.completedFileMigrations = db.dataset_migration_logs.countDocuments({status:'completed'});
print(JSON.stringify(totals));
""", operation="盘点资源与校验基线", progress=True)

    def prepare(self, migration, initial_password):
        self.up("source-mongo", "source-pg", "source-aiproxy-pg", "source-fastgpt-minio",
                "source-mysql", "glowlink-mongo", "glowlink-vector", "glowlink-aiproxy-pg",
                "glowlink-minio", "glowlink-redis")
        self.restore_stores()
        section("升级候选数据结构")
        baseline = self.resource_state("source-mongo", self.config["old_mongo"])
        if baseline["customSystemTools"]:
            fail("旧版含自定义系统工具，需要先制定独立的工具迁移方案。")
        rollback_plan = self.dataset_file_refs("source-mongo", self.config["old_mongo"], forward=False)
        if rollback_plan["changes"] or rollback_plan["issues"]:
            report = self.path / "rollback-dataset-files-preview.json"
            save_json(report, rollback_plan)
            if rollback_plan["issues"]:
                fail(f"旧版存在无法安全回滚的知识库文件引用，请检查报告 {report}。")
            confirm("继续", f"冷备中有 {len(rollback_plan['changes'])} 个知识库文件已指向 MinIO。"
                    f"回滚时须确认恢复旧版可读的 GridFS 引用。预检报告：{report}。")
        save_json(self.path / "source-resources.json", baseline)
        print("候选已导入数据库和对象。", flush=True)
        self.restore_completed_dataset_migrations()
        self.upgrade_414()
        self.copy_activation(load_json(migration.target_activation))
        self.upgrade_415(baseline)
        self.rekey_secrets()
        self.host = migration.preview_host
        self.start_validation_gateway()
        self.ensure_root_ownership(baseline)
        self.upgrade_416(baseline)
        migration.update(phase="validation_pending", candidate_checkpoint=candidate_checkpoint(self.path),
                         applied_model_aliases=None)
        self.connect_model_networks(migration)
        self.finish(migration, initial_password)

    def start_validation_gateway(self):
        self.up("glowlink-gateway", "glowlink-aiproxy", dependencies=True)
        wait_http(self.port, LICENSE_STATUS_ROUTE, 600, host=self.host)
        self.check_activation("4.16.2")

    def connect_model_networks(self, migration):
        self.up("source-mongo", "source-aiproxy-pg")
        self.wait_mongo("source-mongo", self.config["old_mongo"])
        self.wait_pg("source-aiproxy-pg")
        services = {legacy: {"container": self.cid(service), "state": "running"}
                    for legacy, service in (("mongo", "source-mongo"), ("aiproxy_pg", "source-aiproxy-pg"))}
        endpoints = model_endpoints(services, self.config["old_mongo"])
        compose = migration.target_compose()
        routes = discover_model_routes(migration.state["source"], compose, endpoints,
                                       migration.state.get("model_networks", []),
                                       migration.state.get("model_network_routes", []))
        attachment_file = self.path / "model-network-attachments.json"
        previous = load_json(attachment_file) if attachment_file.is_file() else {}
        for caller in CALLERS:
            needed = {row["network"] for row in routes if row["caller"] == caller and row.get("network")}
            known = set(previous.get(caller, []))
            if not (needed or known):
                continue
            cid = self.cid(caller)
            raw = run(["docker", "inspect", "--format", "{{json .NetworkSettings.Networks}}", cid],
                      f"核对候选 {caller} 的网络")
            attached = set(json.loads(raw) or {})
            for name in sorted((known - needed) & attached):
                run(["docker", "network", "disconnect", name, cid], f"撤回候选 {caller} 的旧模型网络 {name}")
            previous[caller] = sorted(needed)
            save_json(attachment_file, previous)
            for name in sorted(needed - attached):
                run(["docker", "network", "connect", name, cid], f"连接候选 {caller} 到模型网络 {name}")
        self.model_routes = routes
        migration.update(model_network_routes=routes)

    def finish(self, migration, initial_password):
        baseline = load_json(self.path / "source-resources.json")
        if migration.state["phase"] == "validation_pending":
            section("校验候选数据与模型绑定")
            candidate = self.resource_state("glowlink-mongo", self.config["new_mongo"])
            self.check_resource_identity(baseline, candidate)
            aliases = migration.state.get("model_aliases", {})
            retained = self.check_retained_embeddings(migration.state.get("retained_embeddings", []))
            applied = migration.state["applied_model_aliases"]
            if applied != aliases:
                catalog_ready = self.model_catalog_ready(baseline)
                self.validate_vector_models(baseline, aliases, bind=True, retained=retained)
                if applied is None and catalog_ready:
                    result = self.dry_and_apply("4163/backfillModelReferences")
                    self.report_model_backfill(result)
                migration.update(applied_model_aliases=aliases)
            self.validate_vector_models(baseline, aliases, retained=retained)
            self.validate_resources(baseline)
            migration.update(phase="accounts_pending")
        section("导入并验证若依账号")
        self.wait("源 MySQL 副本", lambda: self.exec(
            "source-mysql", "sh", "-ec", MYSQL_CLI, "mysql", self.config["mysql"],
            stdin="SELECT 1;").strip() == "1")
        accounts, orgs = self.plan_accounts(migration.state["account_overrides"],
                                           migration.state["account_auto_suffix"])
        if accounts and initial_password is None:
            print("如账号已在上次提交，请输入上次使用的初始密码以验证登录。", flush=True)
            initial_password = read_initial_password()
        self.install_accounts(accounts, orgs, baseline, initial_password or DEFAULT_INITIAL_PASSWORD)
        migration.update(phase="candidate_ready")

    def ensure_root_ownership(self, baseline):
        config = json.dumps({"team": baseline["teamId"], "owner": baseline["memberId"]})
        code = "const root=" + config + r""";
const team=ObjectId(root.team);
const owner=ObjectId(root.owner);
const collections=['apps','datasets','agent_skills'];
const totals={otherTeam:0, otherOwner:0, shared:0};
for(const name of collections) {
    const c=db.getCollection(name);
    totals.otherTeam+=c.countDocuments({teamId:{$ne:team}});
    totals.otherOwner+=c.countDocuments({teamId:team,tmbId:{$ne:owner}});
}
const sharedFilter={teamId:team, resourceType:{$in:['app','dataset','agentSkill']},
    $or:[{tmbId:{$ne:owner}},{groupId:{$exists:true}},{orgId:{$exists:true}}]};
totals.shared=db.resource_permissions.countDocuments(sharedFilter);
"""
        database = self.config["new_mongo"]
        result = self.mongo("glowlink-mongo", database, code + "print(JSON.stringify(totals));")
        if result["otherTeam"]:
            fail("旧资源中发现无法归属到 root 团队的记录，请核实后重试。")
        if not (result["otherOwner"] or result["shared"]):
            return
        confirm("归属root", f"候选有 {result['otherOwner']} 条资源需要修复所有者，"
                f"以及 {result['shared']} 条非 root 资源授权。确认归属 root 并清除这些候选授权。",
                default_continue=False)
        self.mongo("glowlink-mongo", database, code + r"""
for(const name of collections) {
    db.getCollection(name).updateMany({teamId:team,tmbId:{$ne:owner}},{$set:{tmbId:owner}});
}
db.resource_permissions.deleteMany(sharedFilter);
print(JSON.stringify(db.resource_permissions.countDocuments(sharedFilter)));
""")

    def restore_completed_dataset_migrations(self):
        def query(**parameters):
            return self.dataset_file_refs("glowlink-mongo", self.config["new_mongo"], **parameters)

        plan = query(forward=True)
        if not (plan["changes"] or plan["issues"]):
            return
        report = self.path / "completed-dataset-migrations.json"
        save_json(report, plan)
        if plan["issues"]:
            fail(f"候选存在不明确的历史文件迁移记录，请检查报告 {report}。")
        objects = self.object_manifest("candidate", self.config["private_bucket"])
        if any(objects.get(change["to"]) != change["size"] for change in plan["changes"]):
            fail(f"候选私有桶内的历史迁移对象缺失或大小不符，请检查报告 {report}。")
        print(f"候选的 {len(plan['changes'])} 个知识库原文件已有迁移记录，"
              "将恢复对已核对对象的引用。", flush=True)
        query(changes=plan["changes"])
        if query(forward=True) != {"changes": [], "issues": []}:
            fail("候选的历史文件迁移引用未通过复核。")

    def upgrade_414(self):
        print("使用隔离的 4.14.8.2 处理工具目录、S3 与旧分享记录。", flush=True)
        self.up("bridge-sandbox", "bridge-plugin", "bridge-aiproxy")
        self.up("bridge-414")
        wait_http(self.port, "/api/common/system/getInitData", 600)
        for route in EARLY_COMMUNITY:
            result = self.upgrade(route, {}, route, old_key=True)
            assert_upgrade_result(result, route)
            if route == "initv4144":
                self.wait("历史聊天反馈迁移", self.feedback_migrated, 7200)
        self.stop("bridge-414", "bridge-aiproxy", "bridge-plugin")
        self.stop("bridge-sandbox", grace=5)

    def feedback_migrated(self):
        logs = self.compose("logs", "--no-color", "bridge-414")
        return any(marker in logs for marker in ("No chats with feedback found",
                                                   "Migration feedback completed!"))

    def upgrade_415(self, baseline):
        print("使用隔离的 4.15.4 预检会话索引并清理历史工作流结构。", flush=True)
        self.up("glowlink-aiproxy", "glowlink-code-sandbox", "opensandbox-server",
                "glowlink-agent-sandbox-proxy", "glowlink-volume-manager", dependencies=True)
        self.up("bridge-415")
        self.up("glowlink-plugin")
        wait_http(self.port, "/api/common/system/getInitData", 600)
        self.check_activation("4.15.4")
        self.dry_and_apply("dataClean/cleanupDuplicateChats", old_key=True,
                           body={"sampleLimit": 20},
                           needed=lambda x: x.get("duplicateDocumentCount", 0) > 0)
        if baseline["v1"]:
            self.dry_and_apply("dataClean/v1WorkflowToV2", old_key=True)
        self.dry_and_apply("dataClean/initWorkflowData", old_key=True,
                           body={"batchSize": 1000, "writeBatchSize": 10},
                           needed=lambda x: (x["total"]["fixableDocumentCount"] > 0
                                             or x["total"]["formatChangedDocumentCount"] > 0))
        # The 4.11.1 source predates Skill Debug and Agent Sandbox. The 4.16
        # sandbox dry-run below is authoritative for later-shaped records.
        result = self.upgrade("initv4151", {}, "initv4151", old_key=True)
        assert_upgrade_result(result, "initv4151")
        self.stop("bridge-415", "glowlink-plugin")

    def upgrade_416(self, baseline):
        print("执行 HTTP 工具、沙盒和工具 Schema 迁移。", flush=True)
        for route in ("4160/initHttpToolSchema", "4160/initUserSandbox",
                      "4161/initToolJsonSchemaStorage"):
            self.dry_and_apply(route)
        self.normalize_legacy_workflow_config()
        if baseline["team_group_members"]:
            self.dry_and_apply("4164/backfillGroupMemberTeamId")

    def model_catalog_ready(self, baseline):
        database = self.config["new_mongo"]
        model_count = lambda: self.mongo(
            "glowlink-mongo", database, "print(db.ai_models.countDocuments({scope:'system'}));")
        run_backfill = baseline["legacyModels"] or baseline["apps"] or baseline["datasets"]
        if run_backfill:
            self.wait("新版系统模型初始化", model_count, 180)
        return bool(run_backfill or model_count())

    def report_model_backfill(self, result):
        if not isinstance(result, dict):
            fail("4163 未返回模型回填统计，请检查候选升级报告。")
        references = result.get("references") or result.get("groups") or result
        report = {scope: {key: stats.get(key, 0)
                          for key in ("scanned", "missing", "unresolved", "conflicts")}
                  for scope, stats in references.items() if isinstance(stats, dict)}
        path = self.path / "model-backfill-summary.json"
        save_json(path, report)
        for scope, stats in report.items():
            if stats["missing"] or stats["unresolved"]:
                print(f"模型回填 {scope}：缺失 {stats['missing']}，未解析 {stats['unresolved']}。"
                      f"报告：{path}", flush=True)
        if any(stats["conflicts"] for stats in report.values()):
            fail(f"模型回填出现写入冲突。请检查 {path}。")

    def check_retained_embeddings(self, requested):
        if not requested:
            return set()
        names = self.mongo("source-mongo", self.config["old_mongo"], """
const disabled = db.system_models.find(
    {'metadata.type':'embedding','metadata.isActive':false}, {model:1}
).map(row => row.model);
print(JSON.stringify(disabled));
""", operation="核对旧版已停用的嵌入模型")
        unknown = set(requested) - set(names)
        if unknown:
            fail("旧版没有明确停用的同名嵌入模型：" + "、".join(sorted(unknown)) + "。")
        return set(requested)

    def validate_vector_models(self, baseline, aliases, *, bind=False, retained=()):
        mongo = "glowlink-mongo"
        database = self.config["new_mongo"]
        inventory = self.mongo(mongo, database, """
const id = value => value instanceof ObjectId ? value.valueOf() : value || null;
const models = db.ai_models.find({scope:'system'}, {model:1,type:1,isActive:1}).map(row => ({
    id:id(row._id), name:row.model, type:row.type || null, active:row.isActive === true
}));
const datasets = db.datasets.find({type:{$ne:'folder'}}, {vectorModel:1,vectorModelId:1}).map(row => ({
    id:id(row._id), old:row.vectorModel || null, modelId:id(row.vectorModelId)
}));
print(JSON.stringify({models,datasets}));
""", timeout=1800)
        path = self.path / "vector-models.json"
        rows = vector_model_rows(baseline["vectorModels"], inventory, aliases, verify_binding=not bind,
                                 retained=retained)
        used = {row["oldModel"] for row in rows}
        report = {"stage": "plan" if bind else "verify", "rows": rows,
                  "unusedAliases": sorted(aliases.keys() - used)}
        save_json(path, report)
        issues = sum(bool(row["issue"]) for row in rows)
        if issues:
            fail(f"{issues} 个知识库的嵌入模型未通过校验。请核对显式映射与启用状态：{path}。")
        if bind:
            changes = [row for row in rows if row["currentModelId"] != row["expectedModelId"]]
            if changes:
                program = "const changes=" + json.dumps(changes) + r""";
const session = db.getMongo().startSession();
try {
    session.startTransaction({writeConcern:{w:'majority'}});
    const datasets = session.getDatabase(db.getName()).datasets;
    for (const row of changes) {
        const query = {_id:ObjectId(row.id),vectorModel:row.oldModel};
        const before = datasets.findOne(query, {vectorModelId:1});
        const current = before && before.vectorModelId;
        const id = current instanceof ObjectId ? current.valueOf() : current || null;
        if (!before || id !== row.currentModelId) throw Error('Dataset model changed during migration');
        const result = datasets.updateOne(query, {$set:{vectorModelId:row.expectedModelId}});
        if (result.matchedCount !== 1) throw Error('Dataset model binding not written');
    }
    session.commitTransaction();
    print('MIGRATION_VECTOR_BINDINGS_OK');
} finally {
    session.endSession();
}
"""
                output = self.exec(mongo, "sh", "-ec", MONGO_SCRIPT_CLI, "mongo", database,
                                   stdin=program, timeout=1800)
                if "MIGRATION_VECTOR_BINDINGS_OK" not in output.splitlines():
                    fail(f"知识库嵌入模型绑定未完成，请检查 {path}。")
            return
        self.probe_mapped_embeddings(report, path)
        disabled = sum(row["retainedDisabled"] for row in rows)
        if disabled:
            message(f"按显式配置保留 {disabled} 个知识库的原停用模型。检索仍需可用模型渠道。", "警告")
        print(f"已校验 {len(rows)} 个知识库的嵌入模型绑定。报告：{path}", flush=True)

    def probe_mapped_embeddings(self, report, path):
        mapped = [row for row in report["rows"] if row["resolution"] == "alias"]
        if not mapped:
            return
        ids = ", ".join("'" + row["id"] + "'" for row in mapped)
        query = ("SELECT dataset_id, min(vector_dims(vector)), max(vector_dims(vector)) "
                 f"FROM public.modeldata WHERE dataset_id IN ({ids}) GROUP BY dataset_id;")
        probes = {}
        report["probes"] = probes
        try:
            output = self.exec("source-pg", "sh", "-ec", PG_CMD +
                               'exec psql -X -w -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At '
                               '-v ON_ERROR_STOP=1', stdin=query, timeout=1800,
                               operation="核对旧知识库向量维度", progress=True)
            dimensions = {}
            for line in output.splitlines():
                dataset_id, low, high = line.split("|")
                if low and high:
                    dimensions[dataset_id] = [int(low), int(high)]
            for row in mapped:
                row["storedVectorDimensions"] = dimensions.get(row["id"])
            token = self.login("root", self.config["new_root_password"])["token"]
            for model_id in sorted({row["expectedModelId"] for row in mapped}):
                rows = [row for row in mapped if row["expectedModelId"] == model_id]
                sample = next((row for row in rows if row["storedVectorDimensions"]), rows[0])
                probe = probes[model_id] = {"datasetId": sample["id"], "status": "testing_embedding"}
                params = urllib.parse.urlencode({"modelId": model_id})
                result = self.api("/api/admin/settings/model/test?" + params, token=token, timeout=60)
                vectors = result.get("vectors") if isinstance(result, dict) else None
                if (not isinstance(vectors, list) or len(vectors) != 1
                        or not isinstance(vectors[0], list) or not vectors[0]):
                    fail(f"模型 {sample['expectedModel']} 未返回有效嵌入向量。")
                dimension = probe["vectorDimension"] = len(vectors[0])
                if any(row["storedVectorDimensions"] not in (None, [dimension, dimension])
                       for row in rows):
                    fail(f"模型 {sample['expectedModel']} 的检索向量维度与旧向量不一致。")
                probe["status"] = "testing_search"
                result = self.api("/api/core/dataset/searchTest", {
                    "datasetId": sample["id"], "text": "migration validation",
                    "searchMode": "embedding", "usingReRank": False, "limit": 100,
                }, token=token, timeout=60)
                if not isinstance(result, dict) or not isinstance(result.get("list"), list):
                    fail(f"知识库 {sample['id']} 未返回有效检索结果。")
                probe.update(status="passed", hits=len(result["list"]))
        except PreflightError as exc:
            report["probeError"] = str(exc)
            for probe in probes.values():
                if probe["status"] != "passed":
                    probe["failedAt"] = probe["status"]
                    probe["status"] = "failed"
            fail(f"显式映射的嵌入模型调用或检索未通过。明细：{path}。")
        finally:
            save_json(path, report)

    def normalize_legacy_workflow_config(self):
        # Mirrors the supported Glowlink migration in
        # packages/global/core/workflow/migration/legacy/systemConfig.ts.
        def check(apply, mode):
            result = self.mongo("glowlink-mongo", self.config["new_mongo"],
                                "const apply=" + json.dumps(apply) + ";\n" +
                                LEGACY_WORKFLOW_CONFIG_JS, timeout=1800,
                                operation=f"校验工作流配置 {mode}", progress=True)
            save_json(self.path / f"workflow-config-{mode}.json", result)
            if result["issues"]:
                fail("存在无法安全迁入 chatConfig 的旧工作流设置，请查看候选报告。")
            return result

        preview = check(False, "preview")
        if preview["documents"]:
            print(f"将把 {preview['documents']} 条工作流记录的旧配置迁入 chatConfig。", flush=True)
            applied = check(True, "apply")
            if applied["written"] != preview["documents"] or check(False, "verify")["documents"]:
                fail("工作流设置迁移未全部完成。")

    def check_resource_identity(self, before, after):
        for key in ("rootId", "memberId", "teamId", "appIds", "datasetIds",
                    "dataset_collections", "dataset_datas", "dataset_data_texts", "app_versions"):
            if after[key] != before[key]:
                fail(f"候选 glowlink-mongo 与源 source-mongo 的资源校验不一致：{key}。")
        if after["gridfsRefs"]:
            fail("候选 glowlink-mongo 仍有知识库记录引用 GridFS，拒绝切换。")

    def validate_resources(self, before):
        after = self.resource_state("glowlink-mongo", self.config["new_mongo"])
        self.check_resource_identity(before, after)
        # A file row keeps its key and the MinIO private bucket changes independently.
        keys = self.mongo("glowlink-mongo", self.config["new_mongo"], """
const fileRows = db.dataset_collections.find({type:'file'}, {fileId:1,_id:0}).toArray();
print(JSON.stringify(fileRows.map(row=>String(row.fileId || ''))));
""")
        objects = self.object_manifest("candidate", self.config["private_bucket"])
        missing = sum(key not in objects for key in keys)
        if missing:
            fail(f"候选 glowlink-minio 私有桶缺少 {missing} 个知识库原文件对象引用。")
        legacy_images = self.validate_legacy_dataset_images()
        def pg_rows(service, query, operation):
            return self.exec(service, "sh", "-ec", PG_CMD +
                             'exec psql -X -w -U "$POSTGRES_USER" -d "$POSTGRES_DB" '
                             '-Atc "$1"', "psql", query, timeout=1800,
                             operation=operation, progress=True).splitlines()

        vector_source = pg_rows("source-pg", VECTOR_CHECK_SQL, "计算源知识库向量校验值")
        if vector_source != pg_rows("glowlink-vector", VECTOR_CHECK_SQL, "计算候选知识库向量校验值"):
            fail("source-pg 与 glowlink-vector 的向量标识、归属或向量值不一致。")
        channels = "SELECT COUNT(*) FROM public.channels"
        channel_source = pg_rows("source-aiproxy-pg", channels, "统计源模型渠道")
        if channel_source != pg_rows("glowlink-aiproxy-pg", channels, "统计候选模型渠道"):
            fail("source-aiproxy-pg 与 glowlink-aiproxy-pg 的模型渠道数量不一致。")
        counts = {"modeldata": sum(int(line.split("|", 1)[0]) for line in vector_source),
                  "channels": int(channel_source[0])}
        save_json(self.path / "validated-resources.json",
                  {**after, **counts, **legacy_images, "verifiedDatasetObjects": len(keys)})

    def remove_legacy_team_balance(self):
        team_id = load_json(self.path / "source-resources.json")["teamId"]
        removed = self.mongo("glowlink-mongo", self.config["new_mongo"],
                             "const team=ObjectId(" + json.dumps(team_id) + ");\n" + """
const result = db.teams.updateOne({_id:team}, {$unset:{balance:''}}, {writeConcern:{w:'majority'}});
if (result.matchedCount !== 1 || !db.teams.findOne({_id:team,balance:{$exists:false}}, {_id:1})) {
    throw Error('Cannot verify removal of legacy team balance');
}
print(JSON.stringify(result.modifiedCount));
""", operation="移除并复核候选团队的旧余额字段")
        if removed:
            message("已移除候选团队的旧钱包余额字段。", "完成")

    def restore_resource_owners(self):
        section("恢复旧资源名称与所有者")
        baseline = load_json(self.path / "source-resources.json")
        team = baseline["teamId"]
        root = baseline["memberId"]
        resources = self.mongo("source-mongo", self.config["old_mongo"], """
const rows = [];
for (const collection of ['apps','datasets']) {
    db.getCollection(collection).find({}, {name:1,type:1,parentId:1}).forEach(row => {
        rows.push({collection,id:row._id.valueOf(),name:row.name,type:row.type,
                   parent:row.parentId ? String(row.parentId.valueOf()) : null});
    });
}
print(JSON.stringify(rows));
""", operation="读取旧资源归属标记")
        members = self.mongo("glowlink-mongo", self.config["new_mongo"],
                             "const team=ObjectId(" + json.dumps(team) + ");\n" + """
const rows = [];
db.team_members.find({teamId:team}, {userId:1}).forEach(member => {
    const user = db.users.findOne({_id:member.userId}, {'meta.jianmenLegacy.userId':1});
    if (user && user.meta && user.meta.jianmenLegacy) {
        rows.push([String(user.meta.jianmenLegacy.userId),member._id.valueOf()]);
    }
});
print(JSON.stringify(rows));
""", operation="比对迁入账号与旧若依用户 ID")
        if len(dict(members)) != len(members):
            fail("候选中存在重复的旧若依用户 ID，无法安全恢复资源归属。")
        rows = ownership_plan(resources, dict(members), root)
        path = self.path / "resource-ownership.json"
        save_json(path, {"stage": "plan", "rows": rows})
        script = Path(__file__).with_name("migrate_ownership.js").read_text(encoding="utf-8")
        for start in range(0, len(rows), 100):
            payload = {"teamId": team, "rows": rows[start:start + 100]}
            output = self.exec("glowlink-mongo", "sh", "-ec", MONGO_SCRIPT_CLI, "mongo",
                               self.config["new_mongo"], timeout=1800, operation="恢复资源及其访问权限",
                               stdin="const plan=" + json.dumps(payload) + ";\n" + script, progress=True)
            if json.loads(output.strip().splitlines()[-1]) != len(payload["rows"]):
                fail("未能核对全部候选资源的归属。")
        save_json(path, {"stage": "applied", "rows": rows})
        matched = sum(row["reason"] == "matched" for row in rows)
        message(f"核对 {len(rows)} 项资源，{matched} 项归还迁入用户，{len(rows) - matched} 项归 root。报告 {path}。", "完成")
        for row in rows:
            if row["reason"] == "user_not_imported":
                message(f"{safe_text(row['name'])} 的旧用户 ID {row['legacyUserId']} 未匹配到迁入账号，归 root。", "警告")
            if row.get("folderIssue"):
                message(f"{safe_text(row['name'])} 的旧目录链无效，请核对候选中的导航位置。", "警告")

    def reconcile_dataset_models(self, aliases):
        section("核对知识库模型绑定")
        original = self.mongo("source-mongo", self.config["old_mongo"], """
print(JSON.stringify(db.datasets.find({type:{$ne:'folder'}}, {name:1,vectorModel:1,agentModel:1})
    .map(row => ({id:row._id.valueOf(),name:row.name,vector:row.vectorModel || null,text:row.agentModel || null}))));
""", operation="读取旧知识库模型配置")
        inventory = self.mongo("glowlink-mongo", self.config["new_mongo"], """
const models = db.ai_models.find({scope:'system'}, {model:1,type:1,isActive:1})
    .map(row => ({id:row._id.valueOf(),name:row.model,type:row.type,active:row.isActive === true}));
const datasets = db.datasets.find({type:{$ne:'folder'}}, {vectorModelId:1,agentModelId:1})
    .map(row => ({id:row._id.valueOf(),vector:row.vectorModelId ? String(row.vectorModelId.valueOf()) : null,
                 text:row.agentModelId ? String(row.agentModelId.valueOf()) : null}));
print(JSON.stringify({models,datasets}));
""", operation="读取候选平台模型及知识库绑定")
        report = dataset_model_plan(original, inventory, aliases)
        path = self.path / "dataset-models.json"
        save_json(path, {"stage": "plan", **report})
        for row in report["rows"]:
            for key, label in (("vector", "索引模型"), ("text", "文本理解模型")):
                binding = row[key]
                if binding["status"] not in ("enabled", "unset"):
                    reason = {"disabled": "模型已停用", "missing": "模型未登记或绑定缺失",
                              "wrong_type": "模型类型不匹配", "ambiguous": "平台有重名模型"}[binding["status"]]
                    message(f"{safe_text(row['name'])} · {label} {safe_text(binding['expected'] or '未指定')} · {reason}。", "警告")
                elif key == "text" and binding["expected"] != binding["legacy"]:
                    message(f"{safe_text(row['name'])} · {label} {safe_text(binding['legacy'])} → "
                            f"{safe_text(binding['expected'])}。", "映射")
        if report["invalidMappings"] or report["unusedAliases"]:
            for name in report["unusedAliases"]:
                message(f"没有知识库使用映射中的旧文本模型 {safe_text(name)}。", "警告")
            fail(f"文本理解模型映射有误。请修正映射文件，使用同一状态目录续跑。报告 {path}。")
        changes = [{"id": row["id"], "expected": row["text"]["id"], "current": row["text"]["currentId"],
                    "legacy": row["text"]["legacy"]} for row in report["rows"] if row["text"]["legacy"]]
        if changes:
            script = r"""
const session = db.getMongo().startSession();
try {
    session.startTransaction({writeConcern:{w:'majority'}});
    const datasets = session.getDatabase(db.getName()).datasets;
    for (const row of changes) {
        const query = {_id:ObjectId(row.id)};
        const before = datasets.findOne(query, {agentModelId:1});
        if (!before || (before.agentModelId ? String(before.agentModelId.valueOf()) : null) !== row.current) {
            throw Error('Candidate dataset model changed');
        }
        const update = {$set:{agentModel:row.legacy}};
        if (row.expected) update.$set.agentModelId = row.expected;
        else update.$unset = {agentModelId:''};
        if (datasets.updateOne(query, update).matchedCount !== 1) throw Error('Dataset missing');
    }
    session.commitTransaction();
    print(JSON.stringify(changes.length));
} finally {
    session.endSession();
}
"""
            for start in range(0, len(changes), 100):
                batch = changes[start:start + 100]
                output = self.exec("glowlink-mongo", "sh", "-ec", MONGO_SCRIPT_CLI, "mongo",
                                   self.config["new_mongo"], timeout=1800, operation="更新候选知识库文本模型绑定",
                                   stdin="const changes=" + json.dumps(batch) + ";\n" + script)
                if json.loads(output.strip().splitlines()[-1]) != len(batch):
                    fail("未能核对全部候选知识库文本模型绑定。")
        save_json(path, {"stage": "applied", **report})
        message(f"知识库模型核对完成。报告 {path}。", "完成")

    def preserve_workflow_settings(self):
        section("核对工作流节点配置")
        self.up("source-mongo")
        self.wait_mongo("source-mongo", self.config["old_mongo"])
        transform = "\n".join(Path(__file__).with_name(name).read_text(encoding="utf-8")
                              for name in ("workflow_links.js", "workflow_settings.js"))
        read_page = r"""
const query = {[field]:{$type:'array'}};
if (last) query._id = {$gt:ObjectId(last)};
const projection = {_id:1, appId:1, name:1, [field + '.nodeId']:1, [field + '.flowNodeType']:1,
                    [field + '.inputs']:1, [field + '.catchError']:1};
const rows = db.getCollection(collection).find(query, projection).sort({_id:1}).limit(8).map(doc => ({
    id:doc._id.valueOf(), appId:doc.appId ? String(doc.appId) : null, name:doc.name || null,
    nodes:field.split('.').reduce((value,key) => value[key], doc)
}));
print(JSON.stringify(rows));
"""
        report = {"documents": 0, "nodes": 0, "fields": 0, "updated": 0, "linksRepaired": 0, "review": []}
        with timed_task("对照旧版与候选工作流", measure=lambda: f"已核对 {report['nodes']} 个节点"):
            for collection, field in (("apps", "modules"), ("app_versions", "nodes"),
                                      ("app_templates", "workflow.nodes"), ("app_templates", "workflow.modules")):
                context = f"const collection={json.dumps(collection)}, field={json.dumps(field)};\n"
                last = None
                while True:
                    rows = self.mongo("source-mongo", self.config["old_mongo"],
                                      context + "const last=" + json.dumps(last) + ";\n" + read_page,
                                      timeout=1800, operation=f"读取旧工作流 {collection}")
                    if not rows:
                        break
                    output = self.exec("glowlink-mongo", "sh", "-ec", MONGO_SCRIPT_CLI, "mongo",
                                       self.config["new_mongo"], timeout=1800,
                                       operation=f"保留候选工作流设置 {collection}",
                                       stdin=context + "const rows=" + json.dumps(rows) + ";\n" + transform)
                    batch = json.loads(output.strip().splitlines()[-1])
                    for key in ("documents", "nodes", "fields", "updated", "linksRepaired"):
                        report[key] += batch[key]
                    report["review"].extend(batch["review"])
                    last = rows[-1]["id"]
        path = self.path / "workflow-settings.json"
        save_json(path, report)
        message(f"核对了 {report['documents']} 条工作流记录、{report['nodes']} 个节点，"
                f"补齐或恢复 {report['fields']} 个配置字段。原始报告 {path}。", "完成")
        if report["linksRepaired"]:
            message(f"已修复 {report['linksRepaired']} 处回复或交互提示中的 Markdown 链接语法。", "完成")
        if report["review"]:
            message(f"有 {len(report['review'])} 处旧节点配置需要验收时人工核对。", "警告")
            reasons = {"workflow_missing": "找不到对应工作流", "node_missing_or_ambiguous": "找不到唯一对应节点",
                       "node_structure_changed": "节点结构已改变", "input_structure_changed": "输入结构已改变",
                       "input_mode_changed": "旧输入方式在新版需要人工核对",
                       "input_ambiguous": "输入名称重复",
                       "review_input_value": "该输入需现场确认"}
            for row in report["review"]:
                label = row["app"] or row["appId"] or ""
                print(f"  - {safe_text(label)} · {row['collection']} {row['documentId']} · "
                      f"节点 {safe_text(row['nodeId'] or '—')} · 字段 {safe_text(row['field'])} · "
                      f"{reasons[row['reason']]}", flush=True)
        return len(report["review"])

    def convert_dataset_tables(self):
        self.up("source-mongo")
        self.wait_mongo("source-mongo", self.config["old_mongo"])
        path = self.path / "dataset-table-conversion.json"
        plan = self.path / "dataset-table-plan.jsonl"
        read_page = r"""
const table = /<table\b/i;
const query = {$or:[{q:table},{a:table}]};
if (last) query._id = {$gt:ObjectId(last)};
const rows = db.dataset_datas.find(query, {datasetId:1,collectionId:1,q:1,a:1})
    .sort({_id:1}).limit(32).map(row => {
        const fields = {};
        for (const field of ['q','a']) {
            if (typeof row[field] === 'string' && table.test(row[field])) {
                fields[field] = row[field].length > 262144 ? null : row[field];
            }
        }
        return {id:row._id.valueOf(),datasetId:String(row.datasetId),
                collectionId:String(row.collectionId),fields};
    });
print(JSON.stringify(rows));
"""
        apply_page = r"""
const skipped = [];
for (const {id, field, before, after} of changes) {
    const query = {_id:ObjectId(id)};
    const filter = Object.assign({}, query, {$expr:{$eq:[`$${field}`,{$literal:before}]}});
    db.dataset_datas.updateOne(filter, {$set:{[field]:after}},
                             {collation:{locale:'simple'},writeConcern:{w:'majority'}});
    const row = db.dataset_datas.findOne(query, {[field]:1});
    if (!row || row[field] !== after) skipped.push({id,field});
}
print(JSON.stringify(skipped));
"""
        if not plan.is_file():
            temporary = plan.with_suffix(".tmp")
            last = None
            with timed_task("扫描候选知识库的 HTML 表格"), temporary.open("w", encoding="utf-8") as out:
                while True:
                    rows = self.mongo("glowlink-mongo", self.config["new_mongo"],
                                      "const last=" + json.dumps(last) + ";\n" + read_page,
                                      timeout=1800, operation="分页读取候选知识库切片")
                    if not rows:
                        break
                    changes = []
                    skipped = []
                    for row in rows:
                        location = {key: row[key] for key in ("id", "datasetId", "collectionId")}
                        for field, text in row["fields"].items():
                            if text is None:
                                skipped.append(dict(location, field=field, reason="field_too_large"))
                                continue
                            converted, count, reasons = convert_html_tables(text)
                            skipped.extend(dict(location, field=field, reason=reason) for reason in reasons)
                            if count:
                                changes.append(dict(location, field=field, before=text, after=converted, count=count))
                    out.write(json.dumps({"slices": len(rows), "changes": changes, "skipped": skipped}) + "\n")
                    last = rows[-1]["id"]
                out.flush()
                os.fsync(out.fileno())
            temporary.replace(plan)
            sync_dir(plan.parent)
        report = {"slices": 0, "fields": 0, "tables": 0, "skipped": []}
        with timed_task("转换并复核候选表格", measure=lambda: f"已核对 {report['slices']} 个切片"), \
                plan.open(encoding="utf-8") as entries:
            for line in entries:
                batch = json.loads(line)
                changes = batch["changes"]
                report["skipped"].extend(batch["skipped"])
                if changes:
                    output = self.exec("glowlink-mongo", "sh", "-ec", MONGO_SCRIPT_CLI, "mongo",
                                       self.config["new_mongo"], timeout=1800, operation="更新并复核候选表格",
                                       stdin="const changes=" + json.dumps(changes) + ";\n" + apply_page)
                    changed = {(row["id"], row["field"]) for row in json.loads(output.strip().splitlines()[-1])}
                    for row in changes:
                        if (row["id"], row["field"]) in changed:
                            location = {key: row[key] for key in ("id", "datasetId", "collectionId", "field")}
                            report["skipped"].append(dict(location, reason="candidate_changed"))
                        else:
                            report["fields"] += 1
                            report["tables"] += row["count"]
                report["slices"] += batch["slices"]
        self.validate_legacy_dataset_images()
        save_json(path, report)
        message(f"已核对 {report['slices']} 个切片，{report['tables']} 张表格已转为 Markdown。报告 {path}。", "完成")
        if report["skipped"]:
            message(f"有 {len(report['skipped'])} 处未转换，切片位置和原因见报告。", "警告")

    def validate_legacy_dataset_images(self):
        # ObjectId URLs are still served from MongoDB's images collection.
        # They are separate from MinIO objects and the dataset_image GridFS bucket.
        query = r"""
const pattern = /\/api\/system\/img\/([0-9a-f]{24})(?:\.[a-z0-9]+)?(?=$|[\s)"'#?<>])/ig;
const ids = new Set();
db.dataset_datas.find({$or:[{q:/\/api\/system\/img\//},{a:/\/api\/system\/img\//}]},
                     {q:1,a:1}).forEach(row => {
    for (const text of [row.q,row.a]) {
        if (typeof text !== 'string') continue;
        pattern.lastIndex = 0;
        let match;
        while ((match = pattern.exec(text)) !== null) ids.add(match[1].toLowerCase());
    }
});
const images = {};
for (const id of ids) {
    const row = db.images.findOne({_id:ObjectId(id)},{binary:1,metadata:1});
    if (row && row.binary && typeof row.binary.base64 === 'function') {
        images[id] = hex_md5(row.binary.base64());
    }
}
print(JSON.stringify({references:ids.size,images:images}));
"""
        original = self.mongo("source-mongo", self.config["old_mongo"], query, timeout=1800,
                              operation="读取源知识库图片校验值", progress=True)
        candidate = self.mongo("glowlink-mongo", self.config["new_mongo"], query, timeout=1800,
                               operation="读取候选知识库图片校验值", progress=True)
        if any(candidate["images"].get(key) != digest for key, digest in original["images"].items()):
            fail("候选 glowlink-mongo 缺少旧知识库图片引用或与 source-mongo 的图片内容不一致。")
        return {
            "verifiedLegacyDatasetImages": len(original["images"]),
            "missingLegacyDatasetImagesAtSource": original["references"] - len(original["images"]),
        }

    def plan_accounts(self, overrides, auto_suffix):
        rows = self.exec("source-mysql", "sh", "-ec", MYSQL_CLI, "mysql", self.config["mysql"],
                         stdin=ACCOUNT_SQL)
        items = [json.loads(line) for line in rows.splitlines()]
        users, departments = build_account_plan(items, overrides, auto_suffix=auto_suffix)
        with (self.path / "accounts.csv").open("w", encoding="utf-8-sig", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(["旧用户ID", "旧账号", "新账号", "旧部门ID",
                             "目标部门ID", "账号状态"])
            for account in users:
                writer.writerow([csv_cell(account[key]) for key in ("id", "oldLogin", "username",
                                 "oldDept", "org", "status")])
            out.flush()
            os.fsync(out.fileno())
        return users, departments

    def login(self, username, password):
        query = urllib.parse.urlencode({"username": username})
        challenge = self.api("/api/support/user/account/preLogin?" + query)
        result = self.api("/api/support/user/account/loginByPassword", {
            "username": username, "password": sha(password),
            "code": challenge["code"], "language": "zh-CN",
        })
        if not result.get("token"):
            fail("候选登录未返回有效会话。")
        return result

    def copy_activation(self, authorization):
        if not isinstance(authorization, dict) or not authorization.get("licenseCode"):
            fail("读取到的新版激活记录无效。")
        program = (
            "var activation=" + json.dumps(authorization, ensure_ascii=True) + ";\n"
            "try {\n"
            "  db.systemconfigs.deleteMany({type:'license'});\n"
            "  var result=db.systemconfigs.insertOne({type:'license',value:activation,createTime:new Date()});\n"
            "  if (!result.acknowledged) quit(1);\n"
            "  print('MIGRATION_ACTIVATION_OK');\n"
            "} catch (error) { quit(1); }\n"
        )
        output = self.exec("glowlink-mongo", "sh", "-ec", MONGO_CLI, "mongo",
                           self.config["new_mongo"], stdin=program)
        if "MIGRATION_ACTIVATION_OK" not in output.splitlines():
            fail("未能将已激活的新版授权复制到候选数据库。")

    def check_activation(self, version):
        current = self.api(LICENSE_STATUS_ROUTE)
        if not current["status"]["isValid"]:
            fail(f"候选 {version} 无法读取或验证已激活的新版授权，迁移已暂停。")

    def check_compatibility(self, old, extra_origins):
        from migration_compat import (
            SCAN, CHANNEL_SQL, add_probe_findings, build_report, image_samples,
            legacy_addresses, probe_endpoints,
        )

        print("正在检查候选模型渠道、DNS、旧地址和图片链接。", flush=True)
        path = self.path / "compatibility.json"
        report = {"status": "checking"}
        save_json(path, report)
        try:
            inventory = self.mongo("glowlink-mongo", self.config["new_mongo"], SCAN, timeout=1800,
                                   operation="扫描候选模型、旧地址和图片引用", progress=True)
            raw_channels = self.exec("glowlink-aiproxy-pg", "sh", "-ec", PG_CMD +
                                     'exec psql -X -w -U "$POSTGRES_USER" -d "$POSTGRES_DB" '
                                     '-At -v ON_ERROR_STOP=1', stdin=CHANNEL_SQL)
            origins, old_names = legacy_addresses(old, self.host, extra_origins)
            details, targets = build_report(inventory, json.loads(raw_channels), origins, old_names)
            for route in self.model_routes:
                if route.get("network"):
                    targets[route["caller"]].add((route["host"], route["port"]))
            report.update(details)
            save_json(path, report)
            probes = []
            for caller, endpoints in targets.items():
                print(f"从候选 {caller} 探测 {len(endpoints)} 个地址。", flush=True)
                probes.extend(probe_endpoints(self.cid, caller, endpoints))
            report["dockerModelRoutes"] = self.model_routes
            add_probe_findings(report, probes)
            image_samples(report, lambda route: endpoint(
                self.port, route, timeout=8, host=self.host, sample_size=512))
        except (PreflightError, ValueError) as exc:
            detail = str(exc) if isinstance(exc, PreflightError) else "候选返回的体检数据格式无效。"
            report.update(status="failed", checkError=detail)
            save_json(path, report)
            fail(f"候选兼容性体检未完成。报告：{path}。")
        report["status"] = "completed"
        save_json(path, report)
        show_compatibility(report, path)
        show_model_routes(report["dockerModelRoutes"])
        probed = {(row["caller"], row["host"], row["port"]): row for row in report["networkProbes"]}
        for route in report["dockerModelRoutes"]:
            if not route.get("network"):
                continue
            key = (route["caller"], route["host"], route["port"])
            probe = probed.get(key)
            if not probe or probe["tcp"] != "reachable":
                fail(f"候选 {key[0]} 已接入模型网络，但 {key[1]}:{key[2]} 验证失败。"
                     f"请核对模型网络、端口和模型进程，修复后用同一状态目录续跑。报告 {path}。")
        return path, len(report["findings"])

    def install_accounts(self, users, orgs, baseline, initial_password):
        if not users and not orgs:
            return
        license_info = self.api(LICENSE_STATUS_ROUTE)
        if not license_info["status"]["isValid"]:
            fail("候选 Glowlink 授权无效，拒绝导入账号。")
        attempt = json.dumps(self.path.name)
        receipt = self.mongo("glowlink-mongo", self.config["new_mongo"],
                             "print(JSON.stringify(db.jianmen_migration_receipts.findOne("
                             f"{{_id:{attempt}}}, {{_id:1}})));")
        max_users = (license_info.get("license") or {}).get("maxUsers")
        pending = 0 if receipt else len(users)
        limit_error = user_limit_error(max_users, pending + license_info["usage"]["users"])
        if limit_error:
            fail(limit_error)
        root_login = self.login("root", self.config["new_root_password"])
        if str(root_login["user"]["team"]["teamId"]) != baseline["teamId"]:
            fail("新版 root 登录后的团队与源资源归属不一致。")
        if receipt:
            print("账号事务已提交，继续校验账号和登录。", flush=True)
        else:
            print(f"将导入 {len(users)} 个账号和 {len(orgs)} 个部门。旧资源按旧用户 ID 恢复归属，"
                  "有异常部门引用的账号放入“待分配”。", flush=True)
        digest = sha(sha(initial_password))
        payload = {
            "teamId": baseline["teamId"], "rootId": baseline["rootId"],
            "users": [{k: u[k] for k in ("username", "name", "org", "status", "legacy")} for u in users],
            "departments": orgs,
        }
        payload["receipt"] = {"_id": self.path.name, "signature": sha(json.dumps(payload, sort_keys=True))}
        for user in payload["users"]:
            user["digest"] = digest
        script = Path(__file__).with_name("migrate_members.js").read_text(encoding="utf-8")
        output = self.exec(
            "glowlink-mongo", "sh", "-ec", MONGO_SCRIPT_CLI,
            "mongo", self.config["new_mongo"], stdin=(
                "var plan=" + json.dumps(payload, ensure_ascii=True) + ";\n" + script),
            timeout=1800, operation="导入并核对账号和部门", progress=True,
        )
        if "MIGRATION_MEMBERS_OK" not in output.splitlines():
            fail("账号和部门事务未返回完成标记。请检查候选 MongoDB。")
        sample = next((u for u in users if u["status"] == "active" and
                       re.fullmatch(r"u[0-9]+", u["username"])), None)
        if sample is None:
            sample = next((u for u in users if u["status"] == "active"), None)
        if sample:
            logged_in = self.login(sample["username"], initial_password)
            if str(logged_in["user"]["team"]["teamId"]) != baseline["teamId"]:
                fail("迁移样本账号登录后不在目标团队。")
        save_json(self.path / "validated-members.json",
                  {"users": len(users), "departments": len(orgs),
                   "unassigned": sum(u["org"] == "unassigned" for u in users),
                   "sampleLoginVerified": bool(sample)})

    def rekey_secrets(self):
        if self.config["old_aes"] == self.config["new_aes"]:
            return
        database = self.config["new_mongo"]
        ciphertexts = self.mongo("glowlink-mongo", database, r"""
const found = [];
const names = ['apps','app_versions','system_models','app_system_plugins','system_plugin_tools',
    'system_plugins','team_installed_plugins','teams','team_model_bindings','users','openapis'];
function visit(value, path, doc, collection) {
    if (typeof value === 'string') {
        if (/^[0-9a-f]{32}:[0-9a-f]+:[0-9a-f]{32}$/i.test(value)) {
            found.push({collection:collection, id:doc._id.valueOf(), field:path.join('.'), old:value});
        }
        return;
    }
    if (value && (Array.isArray(value) || value.constructor === Object)) {
        for (const key of Object.keys(value)) {
            if (key.includes('.') || key.startsWith('$')) continue;
            visit(value[key], path.concat([key]), doc, collection);
        }
    }
}
for (const name of names) {
    db.getCollection(name).find({}).forEach(doc=>visit(doc, [], doc, name));
}
print(JSON.stringify(found));
""")
        if not ciphertexts:
            return
        print(f"候选发现 {len(ciphertexts)} 个旧格式加密字段，将用新版密钥重新加密。", flush=True)
        image = load_json(self.file)["services"]["glowlink-app"]["image"]
        node = r"""
const crypto=require('crypto');
const data=JSON.parse(require('fs').readFileSync(0,'utf8'));
const oldKey=crypto.scryptSync(data.oldKey,'salt',32);
const newKey=crypto.scryptSync(data.newKey,'salt',32);
const decrypt=(value,key)=>{
  const [iv,body,tag]=value.split(':').map(v=>Buffer.from(v,'hex'));
  const cipher=crypto.createDecipheriv('aes-256-gcm',key,iv);
  cipher.setAuthTag(tag);
  return Buffer.concat([cipher.update(body),cipher.final()]);
};
for (const row of data.rows) {
  let value;
  try { value=decrypt(row.old,oldKey); }
  catch (e) { decrypt(row.old,newKey); row.next=row.old; continue; }
  const iv=crypto.randomBytes(16);
  const cipher=crypto.createCipheriv('aes-256-gcm',newKey,iv);
  const encrypted=Buffer.concat([cipher.update(value),cipher.final()]);
  row.next=[iv,encrypted,cipher.getAuthTag()].map(x=>x.toString('hex')).join(':');
}
process.stdout.write(JSON.stringify(data.rows));
"""
        rewritten = run(
            ["docker", "run", "--rm", "-i", "--network", "none", "--read-only", "--pull", "never",
             "--entrypoint", "node", image, "-e", node],
            "重新加密历史配置", stdin=json.dumps({
                "oldKey": self.config["old_aes"], "newKey": self.config["new_aes"], "rows": ciphertexts,
            }), timeout=900,
        )
        code = "const rows=" + rewritten + r""";
for(const row of rows) {
    const filter={_id:ObjectId(row.id)};
    filter[row.field]=row.old;
    const fields={};
    fields[row.field]=row.next;
    const r=db.getCollection(row.collection).updateOne(filter,{$set:fields});
    if(r.matchedCount!==1) throw Error('Concurrent or missing ciphertext document');
}
print(JSON.stringify(rows.length));
"""
        if self.mongo("glowlink-mongo", database, code, timeout=900) != len(ciphertexts):
            fail("未能校验新版数据密钥更新。")


def dataset_model_plan(original, inventory, aliases):
    by_id = {model["id"]: model for model in inventory["models"]}
    by_name = defaultdict(list)
    for model in inventory["models"]:
        by_name[model["name"]].append(model)
    datasets = {row["id"]: row for row in inventory["datasets"]}
    rows = []
    invalid = []
    used = set()

    def status(model, required_type):
        if not model:
            return "missing"
        if model["type"] != required_type:
            return "wrong_type"
        return "enabled" if model["active"] else "disabled"

    for source in original:
        current = datasets.get(source["id"])
        if current is None:
            fail(f"候选缺少旧知识库 {source['id']}，无法核对模型绑定。")
        previous_vector = by_id.get(current["vector"])
        vector = {"legacy": source["vector"], "expected": previous_vector["name"] if previous_vector else source["vector"],
                  "id": current["vector"], "status": status(previous_vector, "embedding")}
        legacy = source["text"]
        expected = aliases.get(legacy, legacy)
        matches = by_name.get(expected, [])
        model = matches[0] if len(matches) == 1 else None
        result = "unset" if not legacy else "ambiguous" if len(matches) > 1 else status(model, "llm")
        text = {"legacy": legacy, "expected": expected, "id": model["id"] if result in ("enabled", "disabled") else None,
                "currentId": current["text"], "status": result}
        if legacy in aliases:
            used.add(legacy)
            if result != "enabled":
                invalid.append(legacy)
        rows.append({"id": source["id"], "name": source["name"], "vector": vector, "text": text})
    return {"rows": rows, "unusedAliases": sorted(aliases.keys() - used), "invalidMappings": sorted(set(invalid))}


def vector_model_rows(expected, inventory, aliases, *, verify_binding, retained=()):
    models_by_name = defaultdict(list)
    for model in inventory["models"]:
        models_by_name[model.get("name")].append(model)
    models_by_id = {model["id"]: model for model in inventory["models"]}
    datasets = {row["id"]: row for row in inventory["datasets"]}
    rows = []
    for source in expected:
        dataset_id = source["id"]
        old_name = source["model"]
        name = aliases.get(old_name, old_name)
        matches = models_by_name[name]
        model = matches[0] if len(matches) == 1 else {}
        dataset = datasets.get(dataset_id)
        current_id = dataset["modelId"] if dataset else None
        current = models_by_id.get(current_id, {})
        retained_disabled = name == old_name and old_name in retained and model.get("active") is False
        issue = None
        if not isinstance(dataset_id, str) or not re.fullmatch(r"[a-f0-9]{24}", dataset_id):
            issue = "invalid_dataset_id"
        elif not dataset:
            issue = "missing_dataset"
        elif dataset["old"] != old_name:
            issue = "legacy_model_changed"
        elif not matches:
            issue = "model_not_registered"
        elif len(matches) != 1:
            issue = "ambiguous_model_name"
        elif model["type"] != "embedding":
            issue = "wrong_model_type"
        elif not model["active"] and not retained_disabled:
            issue = "disabled_model"
        elif verify_binding and current_id != model["id"]:
            issue = "unexpected_binding"
        rows.append({
            "id": dataset_id, "dataset": source.get("name"), "oldModel": old_name,
            "resolution": "alias" if name != old_name else "exact",
            "expectedModel": name, "expectedModelId": model.get("id"),
            "expectedType": model.get("type"), "expectedActive": model.get("active"),
            "currentModelId": current_id, "currentModel": current.get("name"),
            "currentType": current.get("type"), "currentActive": current.get("active"),
            "retainedDisabled": retained_disabled and issue is None, "issue": issue,
        })
    return rows


def assert_upgrade_result(result, route):
    """Stop on partial migrations even when the HTTP and envelope code succeeded."""
    def has_errors(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key in ("failed", "failedCount", "failedDocuments", "errors", "failures",
                           "invalidSamples", "skippedResourceCount",
                           "unknownDocumentCount", "saveApiValidationErrorDocumentCount",
                           "cleanErrorDocumentCount", "writeBlockedDocumentCount",
                           "writeErrorDocumentCount") and child:
                    return True
                if has_errors(child):
                    return True
        if isinstance(value, list):
            return any(has_errors(item) for item in value)
        return False

    if has_errors(result):
        fail(f"{route} 返回了失败、无效或跳过的记录。请先检查该接口的候选报告。")


def sha(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def csv_cell(value):
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value


def build_account_plan(rows, overrides=None, *, auto_suffix=False):
    raw_departments = {row["id"]: row for row in rows if row["kind"] == "dept"}
    departments = {}
    siblings = set()

    def add_department(ident, parents):
        if ident in departments:
            return
        if ident in parents or ident not in raw_departments:
            fail("旧部门层级存在环或缺失父部门。")
        row = raw_departments[ident]
        parent = row["parent"] if row["parent"] not in ("0", None) else None
        if parent:
            add_department(parent, parents | {ident})
        name = (row["name"] or "").strip()
        sibling = (parent, name.casefold())
        if not name or "/" in name or sibling in siblings:
            fail("旧部门存在空名称、路径分隔符或同级重名，请先处理。")
        siblings.add(sibling)
        departments[ident] = {"id": ident, "parent": parent, "name": name}

    for dept in raw_departments:
        add_department(dept, set())
    overrides = overrides or {}
    user_rows = [row for row in rows if row["kind"] == "user"]
    if overrides.keys() - {row["id"] for row in user_rows}:
        fail("账号映射文件包含不在迁移范围内的旧用户 ID。")
    groups = defaultdict(list)
    usernames = {}
    for row in user_rows:
        ident = row["id"]
        normalized = (row["login"] or "").strip().lower()
        numeric = bool(re.fullmatch(r"[0-9]+", normalized))
        username = overrides.get(ident, "u" + normalized if numeric else normalized).strip().lower()
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,99}", username) or username == "root":
            fail(f"旧用户 ID {ident} 的新账号不符合规则，请先处理。")
        groups[username].append((ident, numeric and ident not in overrides))
        usernames[ident] = username
    allocated = set(groups)
    for username, members in groups.items():
        if len(members) == 1:
            continue
        if not auto_suffix or sum(not numeric for _, numeric in members) > 1:
            fail("目标账号重名，请核对下列旧用户 ID：" +
                 "、".join(ident for ident, _ in members))
        for ident, numeric in members:
            if not numeric:
                continue
            revised = username + "_" + ident
            if revised in allocated or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,99}", revised):
                fail(f"旧用户 ID {ident} 的后缀账号仍冲突或超出长度，请指定新账号。")
            allocated.add(revised)
            usernames[ident] = revised

    accounts = []
    unassigned = False
    for row in user_rows:
        username = usernames[row["id"]]
        org = row["dept"] if row["dept"] in departments else "unassigned"
        unassigned = unassigned or org == "unassigned"
        legacy = {"userId": row["id"], "deptId": row["dept"], "loginName": row["login"]}
        email = (row.get("email") or "").strip()
        phone = (row.get("phone") or "").strip()
        if len(email) <= 254 and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            legacy["email"] = email
        if re.fullmatch(r"\+?[0-9 -]{5,20}", phone):
            legacy["phone"] = phone
        accounts.append({
            "id": row["id"], "oldLogin": row["login"] or "", "username": username,
            "name": (row["name"] or "").strip() or username,
            "oldDept": row["dept"] or "", "org": org,
            "status": "active" if row["status"] == "0" else "forbidden",
            "legacy": legacy,
        })
    if unassigned:
        if (None, "待分配".casefold()) in siblings:
            fail("旧组织已有同名“待分配”部门，请先确认部门映射。")
        departments["unassigned"] = {"id": "unassigned", "parent": None, "name": "待分配"}
    return accounts, list(departments.values())
