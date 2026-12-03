"""Migration from Jianmen 4.11.1 to Glowlink 4.16.2."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import urllib.parse
import urllib.request


BRIDGE_IMAGES = (
    "glowlink:v4.14.8.2-update-20260617",
    "glowlink:4.15.4-202608011",
)
BRIDGE_DEPENDENCIES = (
    "jianmen-sandbox:v4.14.8", "jianmen-plugin:v0.5.4", "aiproxy:v0.3.5",
)
ACCOUNT_MAPPING_REVIEW = "存在保留名、无效账号或无法自动解决的重名，请通过 --account-map-file 指定新账号。"
ACCOUNT_SUFFIX_CONFIRMATION = "存在目标账号重名，迁移时将提示确认数字账号追加 _旧用户ID。"
SYSTEMD_UNITS = ("ry-mysql.service", "jianmen-admin.service")
LOCALHOST = "127.0.0.1"
LICENSE_STATUS_ROUTE = "/api/system/license/status"
TARGET_FILES = ("docker-compose.yml", ".env", ".images", "prepare-images.sh", "run.sh",
                "nginx/nginx.conf.template")
SOURCE_STORAGE = {
    "mongo": "/data/db",
    "pg": "/var/lib/postgresql/data",
    "aiproxy_pg": "/var/lib/postgresql/data",
    "redis": "/data",
    "fastgpt-minio": "/data",
}
SOURCE_COMPOSE_FILES = {"fastgpt": "docker-compose.yml", "mysql": "ry/docker-compose-mysql.yml"}
TARGET_SERVICES = {
    "glowlink-app", "glowlink-mongo", "glowlink-vector", "glowlink-aiproxy",
    "glowlink-aiproxy-pg", "glowlink-redis", "glowlink-minio", "glowlink-gateway",
    "glowlink-plugin", "glowlink-code-sandbox", "opensandbox-server",
    "glowlink-agent-sandbox-proxy", "glowlink-volume-manager",
}


class PreflightError(Exception):
    pass


def read_model_map(path):
    def unique_names(pairs):
        result = {}
        for old, new in pairs:
            if old in result:
                raise PreflightError(f"模型映射文件含重复的旧模型名：{old}")
            result[old] = new
        return result

    try:
        aliases = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_names)
    except (OSError, ValueError):
        raise PreflightError(f"无法读取模型映射 JSON：{path}") from None
    if not isinstance(aliases, dict) or any(
        not old.strip() or old.strip() != old or not isinstance(new, str)
        or not new.strip() or new.strip() != new for old, new in aliases.items()
    ):
        raise PreflightError("模型映射须为旧模型名到新版模型名的 JSON 对象，名称区分大小写。")
    if any(old != new and aliases.get(new, new) != new for old, new in aliases.items()):
        raise PreflightError("模型映射的目标须直接指向新版模型名，不能串联多个别名。")
    return aliases


def endpoint(port, route, data=None, headers=None, timeout=20, *, host=LOCALHOST, sample_size=None):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    body = json.dumps(data).encode() if data is not None else None
    url_host = f"[{host}]" if ":" in host else host
    request = urllib.request.Request(
        f"http://{url_host}:{port}{route}", data=body,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    with opener.open(request, timeout=timeout) as response:
        if sample_size is not None:
            return response.headers.get_content_type(), len(response.read(sample_size))
        return response.read()


def db_name(uri):
    name = urllib.parse.urlsplit(uri).path.lstrip("/")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise PreflightError("检测到不支持的 MongoDB 库名。")
    return name


def run(args, operation, *, cwd=None, stdin=None, timeout=90):
    try:
        result = subprocess.run(args, cwd=cwd, input=stdin, text=True, encoding="utf-8",
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=dict(os.environ, PWD=str(cwd)) if cwd else None,
                                timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise PreflightError(f"{operation} 超时（{timeout} 秒）") from None
    except OSError as exc:
        raise PreflightError(f"{operation} 失败（{exc.strerror or type(exc).__name__}）") from None
    if result.returncode:
        # Compose and database errors may include connection strings or account data.
        raise PreflightError(f"{operation} 失败（退出码 {result.returncode}）")
    return result.stdout


def compose_config(path, env_file=None, override=None):
    args = ["docker", "compose", "--project-directory", str(path.parent), "-f", str(path)]
    if env_file:
        args += ["--env-file", str(env_file)]
    if override:
        args += ["-f", str(override)]
    return json.loads(run(args + ["config", "--format", "json"], f"解析 {path}", cwd=path.parent))


def assert_local_docker():
    docker_host = os.environ.get("DOCKER_HOST")
    if not docker_host:
        docker_host = run(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
            "检查 Docker context",
        ).strip()
    if not docker_host.startswith("unix://"):
        raise PreflightError("迁移要求使用本机 Docker Unix socket，当前 Docker context 指向其他端点。")
    run(["docker", "version", "--format", "{{.Server.Version}}"], "连接本机 Docker")


def ruoyi_processes(legacy, jar=None):
    deploy_dir = (legacy / "ry").resolve()
    processes = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmd = (entry / "cmdline").read_bytes().split(b"\0")
            if Path(os.fsdecode(cmd[0])).name != "java" or b"-jar" not in cmd:
                continue
            path = Path(os.fsdecode(cmd[cmd.index(b"-jar") + 1]))
            if not path.is_absolute():
                path = (entry / "cwd").resolve(strict=True) / path
            parent = path.parent.resolve()
            resolved = path.resolve()
            if resolved == jar or parent == deploy_dir or deploy_dir in parent.parents:
                processes[int(entry.name)] = resolved
        except (FileNotFoundError, ProcessLookupError, IndexError, PermissionError):
            continue
    return processes


def resolve_ruoyi_jar(legacy, configured=None):
    if configured is None:
        running = set(ruoyi_processes(legacy).values())
        candidates = running or {path.resolve() for path in (legacy / "ry").glob("ruoyi-admin*.jar")
                                 if path.is_file()}
        if len(candidates) != 1:
            raise PreflightError("无法唯一确定旧版若依 JAR，请用 --ruoyi-jar 指定实际启动的文件。")
        configured = candidates.pop()
    jar = configured.resolve()
    if not jar.is_file() or not os.access(jar, os.R_OK):
        raise PreflightError(f"若依 JAR 不存在或不可读：{jar}")
    return jar


def path_checks(legacy, target, ruoyi_jar=None):
    if legacy == target or legacy in target.parents or target in legacy.parents:
        raise PreflightError("新旧部署路径必须独立。")
    for path in (
        legacy / "docker-compose.yml", legacy / "config.json", legacy / "ry/docker-compose-mysql.yml",
        *(target / name for name in TARGET_FILES),
    ):
        if not path.is_file() or not os.access(path, os.R_OK):
            raise PreflightError(f"文件不存在或不可读：{path}")
    for path in (legacy / "data", legacy / "ry/data"):
        if not path.is_dir() or not os.access(path, os.R_OK | os.X_OK):
            raise PreflightError(f"数据目录不存在或不可访问：{path}")
    if not isinstance(json.loads((legacy / "config.json").read_text(encoding="utf-8")), dict):
        raise PreflightError("旧版 config.json 必须包含 JSON 对象。")
    return resolve_ruoyi_jar(legacy, ruoyi_jar)


def validated_bind(service, mount_target, allowed_directory):
    matches = [
        mount for mount in service.get("volumes", [])
        if mount["target"] == mount_target and mount["type"] == "bind"
    ]
    if len(matches) != 1:
        raise PreflightError(f"无法唯一确定容器目录 {mount_target} 的宿主机数据目录。")
    directory = Path(matches[0]["source"]).resolve(strict=True)
    if not directory.is_dir() or (directory != allowed_directory and
                                  allowed_directory not in directory.parents):
        raise PreflightError(f"数据挂载超出预期目录：{directory}")
    return str(directory)


def disk_bytes(path):
    size = run(["du", "-s", "-B1", "--", str(path)], f"计算磁盘占用 {path}")
    return int(size.split("\t", 1)[0])


def docker_rows():
    rows = run(
        ["docker", "ps", "-a", "--format",
         '{{.Names}}\t{{.State}}\t{{.Label "com.docker.compose.project"}}\t'
         '{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.project.config_files"}}'],
        "检查 Docker 容器",
    )
    return [line.split("\t") for line in rows.splitlines()]


def source_compose_file(config):
    base, separator, override = config.partition(",")
    if separator and not re.fullmatch(r".+/source-(?:fastgpt|mysql)-images\.json", override):
        return config
    return base


def deployment_state(rows, legacy, target, target_project):
    source_services = {"fastgpt": {}, "mysql": {}}
    known_files = {str(legacy / relative): group for group, relative in SOURCE_COMPOSE_FILES.items()}
    target_containers = []
    for name, state, project, service, config in rows:
        source_file = source_compose_file(config)
        if source_file in known_files:
            group = source_services[known_files[source_file]]
            if service in group or (group and next(iter(group.values()))["project"] != project):
                raise PreflightError(f"发现多个旧版 Compose 实例：{config}。请保留待迁移实例。")
            group[service] = {
                "container": name, "state": state, "project": project
            }
        if config == str(target / "docker-compose.yml") or project == target_project:
            target_containers.append({"container": name, "state": state, "service": service,
                                      "project": project, "config": config})
    return source_services, target_containers


def audit_source_mounts(sources, mounts, images):
    by_container = {entry["container"]: (service, entry) for group in sources.values()
                    for service, entry in group.items() if entry["state"] == "running"}
    if not by_container:
        return [], []
    running = json.loads(run(["docker", "inspect", "--type", "container", *by_container],
                             "核对旧版镜像与实际数据挂载"))
    mismatches = []
    warnings = []
    for info in running:
        service, entry = by_container[info["Name"].lstrip("/")]
        entry.update(image_id=info["Image"], image_ref=info["Config"]["Image"])
        if service in mounts:
            destination = "/var/lib/mysql" if service == "mysql" else SOURCE_STORAGE[service]
            actual = [item for item in info["Mounts"] if item["Destination"] == destination]
            if len(actual) != 1 or Path(actual[0]["Source"]).resolve() != Path(mounts[service]):
                mismatches.append(f"旧版 {service} 运行容器的数据挂载与 Compose 不一致。")
        tagged = images.get(entry["image_ref"])
        if entry["image_ref"] != entry["image_id"] and tagged != entry["image_id"]:
            warnings.append(f"旧版 {service} 使用镜像 {entry['image_id']}，"
                            f"{entry['image_ref']} 当前指向 {tagged or '无标签'}。迁移将固定运行镜像。")
    return mismatches, warnings


def mysql_aggregate(container, database):
    # Use a read-only transaction and return counters only. Cast identifiers for
    # departmental checks on the server and never export passwords in preflight.
    # RuoYi SysUser.isAdmin identifies the built-in super administrator by ID 1.
    sql = """
SET SESSION TRANSACTION READ ONLY;
START TRANSACTION WITH CONSISTENT SNAPSHOT;
SELECT JSON_OBJECT(
  'active_users', COUNT(*),
  'numeric_logins', COALESCE(SUM(u.login_name REGEXP '^[0-9]+$'),0),
  'non_letter_logins', COALESCE(SUM(u.login_name NOT REGEXP '^[A-Za-z]+$'),0),
  'reserved_root_logins', COALESCE(SUM(LOWER(TRIM(u.login_name))='root'),0),
  'active_without_active_department',
      COALESCE(SUM(d.dept_id IS NULL),0)
) FROM sys_user u LEFT JOIN sys_dept d ON u.dept_id=d.dept_id
  AND d.del_flag='0' AND d.status='0' WHERE u.user_id<>1 AND u.del_flag='0' AND u.status='0';
SELECT JSON_OBJECT('excluded_ruoyi_super_admin', COALESCE(SUM(
                     user_id=1 AND del_flag='0' AND status IN ('0','1')),0),
                   'disabled_users', COALESCE(SUM(user_id<>1 AND del_flag='0' AND status='1'),0),
                   'deleted_users', COALESCE(SUM(del_flag='2'),0),
                   'unknown_user_states', COALESCE(SUM(CASE WHEN
                     user_id=1 OR del_flag='2' OR (del_flag='0' AND status IN ('0','1'))
                     THEN 0 ELSE 1 END),0))
FROM sys_user;
WITH normalized AS (
  SELECT user_id, TRIM(login_name) REGEXP '^[0-9]+$' AS numeric_login,
         CASE WHEN TRIM(login_name) REGEXP '^[0-9]+$'
              THEN CONCAT('u',TRIM(login_name)) ELSE LOWER(TRIM(login_name)) END AS target
  FROM sys_user WHERE user_id<>1 AND del_flag='0' AND status IN ('0','1')
), grouped AS (
  SELECT target, COUNT(*) AS group_count FROM normalized GROUP BY target
), with_suffix AS (
  SELECT CASE WHEN n.numeric_login AND g.group_count>1 THEN CONCAT(n.target,'_',n.user_id)
              ELSE n.target END AS candidate
  FROM normalized n JOIN grouped g ON n.target <=> g.target
)
SELECT JSON_OBJECT(
    'conflicting_target_logins', COALESCE(SUM(group_count>1),0),
    'unsupported_target_logins', COALESCE(SUM(target NOT REGEXP '^[a-z][a-z0-9_.-]{0,99}$'
                                             OR target='root' OR target IS NULL),0),
    'unresolved_target_logins', (
      SELECT COUNT(*) FROM (
        SELECT candidate FROM with_suffix GROUP BY candidate
        HAVING COUNT(*)>1 OR CHAR_LENGTH(candidate)>100
      ) AS unresolved
    )
)
FROM grouped;
SELECT JSON_OBJECT(
  'active_departments', COUNT(*),
  'roots', COALESCE(SUM(COALESCE(d.parent_id,0)=0),0),
  'invalid_org_names', COALESCE(SUM(d.dept_name IS NULL OR TRIM(d.dept_name)=''
                                   OR INSTR(d.dept_name,'/')>0),0),
  'missing_active_parent', COALESCE(SUM(COALESCE(d.parent_id,0)<>0 AND p.dept_id IS NULL),0)
) FROM sys_dept d LEFT JOIN sys_dept p ON d.parent_id=p.dept_id
  AND p.del_flag='0' AND p.status='0' WHERE d.del_flag='0' AND d.status='0';
WITH RECURSIVE reachable (dept_id) AS (
  SELECT dept_id FROM sys_dept WHERE COALESCE(parent_id,0)=0 AND del_flag='0' AND status='0'
  UNION ALL
  SELECT d.dept_id FROM sys_dept d JOIN reachable p ON p.dept_id=d.parent_id
  WHERE d.del_flag='0' AND d.status='0'
)
SELECT JSON_OBJECT('departments_unreachable_from_root',
                   (SELECT COUNT(*) FROM sys_dept WHERE del_flag='0' AND status='0')-COUNT(*))
FROM reachable;
SELECT JSON_OBJECT('ambiguous_sibling_names', COUNT(*)) FROM (
  SELECT COALESCE(parent_id,0), TRIM(dept_name) FROM sys_dept WHERE del_flag='0' AND status='0'
  GROUP BY COALESCE(parent_id,0), TRIM(dept_name) HAVING COUNT(*)>1
) collisions;
ROLLBACK;
"""
    query = run(
        ["docker", "exec", "-i", container, "sh", "-ec",
         'export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; exec mysql -uroot '
         '--default-character-set=utf8mb4 --batch --raw --skip-column-names --database="$1"',
         "mysql", database],
        "只读盘点若依账户和部门", stdin=sql,
    )
    counters = {}
    for line in query.splitlines():
        counters.update(json.loads(line))
    return counters


def fastgpt_aggregate(services, database):
    mongo = services.get("mongo", {})
    pg = services.get("pg", {})
    if any(service.get("state") != "running" for service in (mongo, pg)):
        return None
    expression = """
const names = ['users','teams','team_members','team_orgs','apps','app_versions',
               'datasets','dataset_collections','dataset_datas','dataset_data_texts',
               'dataset.files','dataset.chunks','resource_permissions','chats','dataset_trainings',
               'app_system_plugins'];
const totals = {};
names.forEach(n => totals[n] = db.getCollection(n).countDocuments({}));
totals.root_users = db.users.countDocuments({username:'root'});
totals.gridfs_file_refs = db.dataset_collections.countDocuments({
  type:'file', fileId:{$regex:/^[0-9a-f]{24}$/i}
}) + db.dataset_collections.countDocuments({type:'file',fileId:{$type:'objectId'}});
totals.completed_file_migrations = db.dataset_migration_logs.countDocuments({status:'completed'});
totals.duplicate_chat_keys = db.chats.aggregate([
  {$group: {_id: {appId:'$appId',chatId:'$chatId'}, n: {$sum:1}}},
  {$match:{n:{$gt:1}}}, {$count:'total'}
]).toArray().reduce((total,row)=>total+row.total,0);
print(JSON.stringify(totals));
"""
    counts = run(
        ["docker", "exec", mongo["container"], "sh", "-ec",
         'exec mongo --quiet -u "$MONGO_INITDB_ROOT_USERNAME" '
         '-p "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin "$1" --eval "$2"',
         "mongo", database, expression],
        "只读盘点旧 FastGPT MongoDB",
    )
    vectors = run(
        ["docker", "exec", pg["container"], "sh", "-ec",
         'export PGPASSWORD="$POSTGRES_PASSWORD"; exec psql -X -w '
         '-U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SELECT COUNT(*) FROM public.modeldata"'],
        "只读盘点旧 FastGPT 向量",
    )
    return dict(json.loads(counts.strip()), vectors=int(vectors.strip()))


def image_inventory(images):
    local = run(["docker", "image", "ls", "--no-trunc", "--format",
                 "{{.Repository}}:{{.Tag}}\t{{.ID}}"], "检查本机镜像")
    indexed = dict(line.split("\t") for line in local.splitlines())
    return {image: indexed.get(image) for image in sorted(images)}


def incompatible_images(images):
    local = [image for image, image_id in images.items() if image_id]
    if not local:
        return []
    platform = run(["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"],
                   "检查 Docker 平台").strip()
    platforms = run(["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", *local],
                    "检查离线镜像平台").splitlines()
    if len(platforms) != len(local):
        raise PreflightError("无法核对本机镜像平台。")
    return [f"{image} ({actual})" for image, actual in zip(local, platforms) if actual != platform]


def unit_state(unit):
    output = run(["systemctl", "show", "--property=LoadState,ActiveState,UnitFileState", unit],
                 f"查询 systemd 服务 {unit}")
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def gateway_http_binding(compose):
    bindings = [port for port in compose["services"]["glowlink-gateway"].get("ports", [])
                if port["target"] == 80 and port.get("protocol", "tcp") == "tcp"]
    published = str(bindings[0].get("published", "")) if len(bindings) == 1 else ""
    if not published.isdigit() or not 1 <= int(published) <= 65535:
        raise PreflightError("新版网关须为容器 HTTP 80 端口配置一个固定的宿主机 TCP 端口。")
    return bindings[0]


def gateway_endpoint(compose):
    binding = gateway_http_binding(compose)
    host = binding.get("host_ip") or LOCALHOST
    return {"0.0.0.0": LOCALHOST, "::": "::1"}.get(host, host), int(binding["published"])


def user_limit_error(max_users, required_users):
    if max_users and required_users > max_users:
        return (f"新版授权最多允许 {max_users} 个账号，本次需要 {required_users} 个席位"
                "（含 root）。请在新版页面更新授权后重试。")
    return None


def read_initialized_target(target, compose, containers):
    data = target / "data"
    if data.is_symlink():
        raise PreflightError("新版 data 为符号链接，请核实目标数据目录。")
    if not data.is_dir() or not containers:
        raise PreflightError("请先用新版 run.sh up 启动 4.16.2，并在页面激活。旧版需保持运行。")
    config = str(target / "docker-compose.yml")
    if any(row["project"] != compose["name"] or row["config"] != config for row in containers):
        raise PreflightError("新版 Compose 项目名被其他部署占用，请核实后再迁移。")
    running = {}
    for row in containers:
        if row["state"] != "running":
            continue
        if row["service"] in running:
            raise PreflightError("发现多个同名新版服务实例，无法确认要迁移的目标。")
        running[row["service"]] = row["container"]
    if not {"glowlink-mongo", "glowlink-gateway", "glowlink-aiproxy-pg"} <= running.keys():
        raise PreflightError("新版尚未启动完成，请启动并完成激活后再预检。")
    storage_targets = {"glowlink-mongo": "/data/db",
                       "glowlink-aiproxy-pg": "/var/lib/postgresql/data"}
    store_info = json.loads(run(["docker", "inspect", *(running[s] for s in storage_targets)],
                                "核对新版初始化数据库挂载"))
    mounts_by_name = {item["Name"].lstrip("/"): item["Mounts"] for item in store_info}
    for service, destination in storage_targets.items():
        expected = validated_bind(compose["services"][service], destination, data)
        actual = [mount for mount in mounts_by_name[running[service]]
                  if mount["Destination"] == destination and mount["Type"] == "bind"]
        if len(actual) != 1 or Path(actual[0]["Source"]).resolve() != Path(expected):
            raise PreflightError(f"新版 {service} 的实际数据挂载与 Compose 不一致。")
    host, port = gateway_endpoint(compose)
    try:
        response = json.loads(endpoint(port, LICENSE_STATUS_ROUTE, timeout=10, host=host))
        status = response["data"]
        valid = response["code"] == 200 and status["status"]["isValid"]
    except (OSError, ValueError, KeyError, TypeError):
        raise PreflightError("无法读取新版授权状态，请确认网关已启动。") from None
    if not valid:
        raise PreflightError("请在当前新版页面完成激活，再启动迁移。")
    environment = compose["services"]["glowlink-app"]["environment"]
    database = db_name(environment["MONGODB_URI"])
    defaults = {
        "homeTabTitle": (environment.get("SYSTEM_TITLE") or "Glowlink").strip(),
        "slogan": (environment.get("SYSTEM_SLOGAN") or "欢迎使用 Glowlink AI Agent 平台").strip(),
    }
    query = "const defaults=" + json.dumps(defaults) + ";\n" + """
const names = ['apps','app_versions','datasets','dataset_collections','dataset_datas',
               'agent_skills','chats','chatitems','openapis','outlinks','chat_settings'];
const counts = {};
names.forEach(n => counts[n] = db.getCollection(n).countDocuments({}));
// Opening the portal creates these two linked records even on an unused install.
// Ignore only the factory-default pair. Custom portal settings are business data.
if (counts.apps === 1 && counts.chat_settings === 1) {
    const root = db.users.findOne({username:'root'}, {_id:1});
    const owner = root && db.team_members.findOne({userId:root._id,role:'owner'});
    const app = owner && db.apps.findOne({
        teamId:owner.teamId, tmbId:owner._id, name:'首页聊天', type:'hidden', version:'v2',
        avatar:'core/app/type/simple', intro:'', parentId:null, deleteTime:null,
        modules:{$size:0}, edges:{$size:0}, 'chatConfig.variables':{$size:0},
        scheduledTriggerConfig:{}, resourceRefs:{skillIds:[]}, inheritPermission:true
    });
    const setting = app && db.chat_settings.findOne({
        teamId:owner.teamId, appId:app._id, enableHome:true, slogan:defaults.slogan,
        homeTabTitle:defaults.homeTabTitle, dialogTips:'我们聊点什么？',
        wideLogoUrl:'/imgs/chat/glowlink_banner.svg',
        squareLogoUrl:'/imgs/chat/glowlink_banner_fold.svg',
        quickAppIds:{$size:0}, selectedTools:{$size:0}, favouriteTags:{$size:0}
    });
    const onlyKeys = (row, allowed) => Object.keys(row).every(key => allowed.includes(key));
    if (setting
        && onlyKeys(setting, ['_id','__v','teamId','appId','enableHome','slogan','homeTabTitle',
                              'dialogTips','wideLogoUrl','squareLogoUrl','quickAppIds',
                              'selectedTools','favouriteTags'])
        && onlyKeys(app, ['_id','__v','teamId','tmbId','name','type','version','avatar','intro',
                          'parentId','deleteTime','modules','edges','chatConfig','updateTime',
                          'scheduledTriggerConfig','resourceRefs','inheritPermission'])
        && onlyKeys(app.chatConfig, ['_id','variables'])
        && !db.resource_permissions.findOne({resourceId:{$in:[app._id,app._id.valueOf()]}})) {
        counts.apps = 0;
        counts.chat_settings = 0;
    }
}
const auth = db.systemconfigs.find({type:'license'}, {_id:0,value:1}).limit(2).toArray();
print(JSON.stringify({
    counts: counts, users: db.users.countDocuments({}), root: db.users.countDocuments({username:'root'}),
    teams: db.teams.countDocuments({}), members: db.team_members.countDocuments({}),
    authorizations: auth
}));
"""
    mongo = running["glowlink-mongo"]
    result = json.loads(run(
        ["docker", "exec", mongo, "sh", "-ec",
         'exec mongo --quiet -u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" '
         '--authenticationDatabase admin "$1" --eval "$2"', "mongo", database, query],
        "核对新版初始化数据和授权记录",
    ).strip().splitlines()[-1])
    if (any(result["counts"].values()) or result["users"] != 1 or result["root"] != 1
            or result["teams"] != 1 or result["members"] != 1):
        populated = [f"{name}={count}" for name, count in result["counts"].items() if count]
        if result["users"] != 1 or result["root"] != 1 or result["teams"] != 1 or result["members"] != 1:
            populated.append(f"账号={result['users']}，root={result['root']}，"
                             f"团队={result['teams']}，成员={result['members']}")
        raise PreflightError("新版已有业务数据或非初始账号，请使用只初始化和激活的部署（"
                             + "、".join(populated) + "）。")
    channels = run(
        ["docker", "exec", running["glowlink-aiproxy-pg"], "sh", "-ec",
         'export PGPASSWORD="$POSTGRES_PASSWORD"; exec psql -X -w -U "$POSTGRES_USER" '
         '-d "$POSTGRES_DB" -Atc "SELECT COUNT(*) FROM public.channels"'],
        "核对新版初始模型渠道",
    )
    if int(channels.strip()):
        raise PreflightError("新版已配置模型渠道，请使用只初始化和激活的部署。")
    auth = result["authorizations"]
    if len(auth) != 1 or not isinstance(auth[0].get("value"), dict) or not auth[0]["value"].get("licenseCode"):
        raise PreflightError("新版 MongoDB 中没有唯一的已激活授权记录。")
    return auth[0]["value"], (status.get("license") or {}).get("maxUsers")


def require_environment(services, requirements):
    for name, keys in requirements.items():
        environment = services[name].get("environment", {})
        missing = [key for key in keys if not environment.get(key)]
        if missing:
            raise PreflightError(f"Compose 服务 {name} 缺少环境变量：" + "、".join(missing))


def validate_stage_template(compose, target):
    services = compose["services"]
    missing = TARGET_SERVICES - services.keys()
    if missing:
        raise PreflightError("新版 Glowlink Compose 缺少服务：" + "、".join(sorted(missing)))
    require_environment(services, {
        "glowlink-app": ("MONGODB_URI", "ROOT_KEY", "DEFAULT_ROOT_PSW", "AES256_SECRET_KEY",
                         "STORAGE_PUBLIC_BUCKET", "STORAGE_PRIVATE_BUCKET"),
        "glowlink-minio": ("MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD"),
    })
    app_env = services["glowlink-app"]["environment"]
    if app_env["STORAGE_PUBLIC_BUCKET"] == app_env["STORAGE_PRIVATE_BUCKET"]:
        raise PreflightError("目标公有桶与私有桶相同。")
    networks = compose.get("networks", {})
    if not {"data", "codesandbox"} <= networks.keys():
        raise PreflightError("新版 Compose 缺少候选所需的 data 或 codesandbox 网络。")
    external = {key for key, value in networks.items() if value.get("external")}
    if external & {"data", "codesandbox"} or any(
        external.intersection(service.get("networks", {})) for name, service in services.items()
        if name not in ("glowlink-app", "glowlink-aiproxy")
    ):
        raise PreflightError("新版外部模型网络只能供 glowlink-app 或 glowlink-aiproxy 使用。")
    if any(config.get("external") for config in compose.get("configs", {}).values()):
        raise PreflightError("新版 Compose 使用了外部配置，无法隔离候选。")
    if compose.get("volumes") or compose.get("secrets"):
        raise PreflightError("新版模板包含未适配的 Compose volumes 或 secrets。")
    for name, service in services.items():
        if any(service.get(key) for key in ("privileged", "network_mode", "volumes_from", "pid")):
            raise PreflightError(f"新版服务 {name} 使用未适配的容器运行权限。")
        for mount in service.get("volumes", []):
            source = Path(mount["source"]).resolve()
            data_mount = source == target / "data" or target / "data" in source.parents
            if mount["type"] != "bind" or (
                not data_mount and not mount.get("read_only") and source != Path("/run/docker.sock")
                and source != Path("/var/run/docker.sock")
            ):
                raise PreflightError(f"新版服务 {name} 使用未适配的候选挂载：{source}。")
    gateway_http_binding(compose)


def inspect(legacy, target, *, query_data=True, ruoyi_jar=None):
    ruoyi_jar = path_checks(legacy, target, ruoyi_jar)
    assert_local_docker()
    old = compose_config(legacy / "docker-compose.yml")["services"]
    mysql_stack = compose_config(legacy / "ry/docker-compose-mysql.yml")["services"]
    target_compose = compose_config(target / "docker-compose.yml", target / ".env")
    validate_stage_template(target_compose, target)
    new = target_compose["services"]
    if not SOURCE_STORAGE.keys() | {"fastgpt"} <= old.keys():
        raise PreflightError("旧版 FastGPT Compose 服务与 4.11.1 剑门部署不符。")
    if "mysql" not in mysql_stack:
        raise PreflightError("若依 Compose 缺少 MySQL 服务。")
    require_environment(old, {
        "fastgpt": ("MONGODB_URI", "ROOT_KEY", "AES256_SECRET_KEY"),
        "fastgpt-minio": ("MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD"),
    })
    require_environment(mysql_stack, {"mysql": ("MYSQL_ROOT_PASSWORD",)})
    if (not re.search(r":v?4\.11\.1(?:[-_]|$)", old["fastgpt"]["image"])
            or not re.search(r":v?4\.16\.2(?:[-_]|$)", new["glowlink-app"]["image"])):
        raise PreflightError("新旧主应用镜像不属于脚本支持的 4.11.1 → 4.16.2 版本。")

    mounts = {
        service: validated_bind(old[service], mount, legacy / "data")
        for service, mount in SOURCE_STORAGE.items()
    }
    mysql = mysql_stack["mysql"]
    mounts["mysql"] = validated_bind(mysql, "/var/lib/mysql", legacy / "ry/data")
    target_project = target_compose["name"]
    source_services, target_containers = deployment_state(docker_rows(), legacy, target, target_project)
    mysql_container = source_services["mysql"].get("mysql", {})
    database = mysql.get("environment", {}).get("MYSQL_DATABASE") or "ry"
    mongo_uri = old["fastgpt"].get("environment", {}).get("MONGODB_URI", "")
    mongo_database = mongo_uri.rsplit("/", 1)[-1].split("?", 1)[0]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", mongo_database):
        raise PreflightError("无法从旧版 MONGODB_URI 安全确定业务数据库名。")
    units = {unit: unit_state(unit) for unit in SYSTEMD_UNITS}
    image_names = {s["image"] for s in new.values()} | set(BRIDGE_IMAGES + BRIDGE_DEPENDENCIES)
    old_names = {s["image"] for s in [*old.values(), *mysql_stack.values()]}
    images = image_inventory(image_names | old_names)
    blockers, warnings = audit_source_mounts(source_services, mounts, images)
    for group, services in (("fastgpt", old), ("mysql", mysql_stack)):
        image_names.update(config["image"] for name, config in services.items()
                           if source_services[group].get(name, {}).get("state") != "running")
    if units["ry-mysql.service"]["ActiveState"] == "active" and mysql_container.get("image_id"):
        if images.get(mysql["image"]) != mysql_container["image_id"]:
            blockers.append(f"systemd 托管的 MySQL 需先恢复原镜像标签："
                            f"docker tag {mysql_container['image_id']} {mysql['image']}")
    images = {name: image_id for name, image_id in images.items() if name in image_names}
    target_data = target / "data"
    target_has_data = target_data.exists() or target_data.is_symlink()
    target_initialized = False
    max_users = None
    if query_data:
        try:
            _, max_users = read_initialized_target(target, target_compose, target_containers)
            target_initialized = True
        except PreflightError as exc:
            blockers.append(str(exc))
    missing = [image for image, image_id in images.items() if not image_id]
    if missing:
        blockers.append("缺少本机镜像：" + "、".join(missing))
    running_images = {entry["image_id"]: entry["image_id"] for group in source_services.values()
                      for entry in group.values() if "image_id" in entry}
    incompatible = incompatible_images({**images, **running_images})
    if incompatible:
        blockers.append("镜像平台与本机 Docker 不符：" + "、".join(incompatible))
    if not shutil.which("rsync"):
        blockers.append("缺少 rsync。")
    backup_bytes = {str(path): disk_bytes(path) for path in (legacy / "data", legacy / "ry/data")}
    users = None
    resources = None
    confirmations = []
    if query_data:
        if mysql_container.get("state") == "running":
            users = mysql_aggregate(mysql_container["container"], database)
            if any(users[key] for key in ("missing_active_parent", "unknown_user_states",
                                          "departments_unreachable_from_root", "invalid_org_names",
                                          "ambiguous_sibling_names")):
                blockers.append("存在异常部门或账号状态，请在正式导入前处理。")
            if users["unsupported_target_logins"] or users["unresolved_target_logins"]:
                blockers.append(ACCOUNT_MAPPING_REVIEW)
            elif users["conflicting_target_logins"]:
                confirmations.append(ACCOUNT_SUFFIX_CONFIRMATION)
            if target_initialized:
                limit_error = user_limit_error(max_users,
                                               users["active_users"] + users["disabled_users"] + 1)
                if limit_error:
                    blockers.append(limit_error)
        else:
            blockers.append("若依 MySQL 当前未运行，无法盘点用户和部门。")
        resources = fastgpt_aggregate(source_services["fastgpt"], mongo_database)
        if resources is None:
            blockers.append("旧 FastGPT MongoDB 或 PostgreSQL 未运行，无法盘点资源。")
        elif resources["root_users"] != 1 or resources["teams"] != 1:
            blockers.append("旧 FastGPT 不是单 root、单团队部署，需要指定资源和账号的目标团队。")
        elif resources["dataset_trainings"]:
            blockers.append("旧 FastGPT 有待处理知识库训练记录，请先完成训练再停机。")
        if resources is not None and resources["app_system_plugins"]:
            blockers.append("旧版含自定义系统工具，需要先制定独立的工具迁移方案。")

    return {
        "legacy": str(legacy), "target": str(target), "target_project": target_project,
        "ruoyi_jar": str(ruoyi_jar),
        "source_units": units,
        "source_containers": source_services, "source_bind_mounts": mounts,
        "target_data_exists": target_has_data, "target_initialized": target_initialized,
        "target_max_users": max_users,
        "target_containers": target_containers,
        "source_data_allocated_bytes": backup_bytes,
        "available_bytes": {"legacy": shutil.disk_usage(legacy).free,
                            "target": shutil.disk_usage(target).free},
        "image_ids": images,
        "ruoyi_counts": users, "fastgpt_counts": resources, "needs_review": blockers,
        "operator_confirmations": confirmations, "warnings": warnings,
    }

