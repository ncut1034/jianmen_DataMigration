"""Operator-facing terminal output, separate from saved JSON reports."""

from collections import defaultdict
import os
import re
import sys


LEVEL_STYLES = {"开始": "1;36", "完成": "1;32", "警告": "1;33", "错误": "1;31", "阻塞": "1;31"}
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def style(text, code, stream):
    if stream.isatty() and os.environ.get("TERM") != "dumb" and "NO_COLOR" not in os.environ:
        return f"\033[{code}m{text}\033[0m"
    return text


def message(text, level, *, stream=None):
    stream = sys.stdout if stream is None else stream
    print(f"{style(f'[{level}]', LEVEL_STYLES.get(level, '1' if level != '进度' else '2'), stream)} {text}",
          file=stream, flush=True)


def section(title, *, minor=False):
    line = ("-" if minor else "=") * 64
    print(f"\n{line}\n{style(title, '1', sys.stdout)}\n{line}", flush=True)


PREFLIGHT_ACTIONS = (
    (("若依 JAR",), "确认旧版正在运行的 JAR 路径，给预检和迁移都加 --ruoyi-jar /实际路径/应用.jar。"),
    (("缺少本机镜像", "镜像平台", "主应用镜像"),
     "核对 README 第 1 步的两个离线包和服务器 CPU 架构。导入缺少的镜像，保留原标签，再预检。"),
    (("缺少 rsync",), "从随包准备的系统离线软件包安装 rsync，再预检。"),
    (("新版已有业务数据", "新版已配置模型渠道"),
     "保留现有新版数据。请另备一套只初始化并完成激活的 4.16.2 部署，再用 --target 指向该目录。"),
    (("个席位", "个账号，本次需要"),
     "在新版页面更新授权，确保授权席位达到报错中的需求数量。授权更新后重新预检。"),
    (("授权", "激活", "新版尚未启动"),
     "在新版目录运行 sudo bash run.sh up，打开新版正式端口的页面。完成激活并确认席位后再预检。"),
    (("验收端口已占用",), "运行 sudo ss -ltnp 查看端口占用，给预检和首次迁移换一个空闲的 --preview-port。"),
    (("验收地址", "无法绑定验收端口"), "运行 ip -4 -br addr 查本机地址。把 --preview-host 改成浏览器可访问的本机 IPv4。"),
    (("空间不足", "同一文件系统"),
     "运行 df -h 查看新版目录所在磁盘。释放足够空间，或选同一文件系统上的独立 --state-dir。"),
    (("已验收或回滚", "已保存新版初始数据", "属于另一组部署"),
     "保留原状态目录。首次发起另一轮迁移时，给预检和迁移指定同一个新 --state-dir。"),
    (("状态目录", "迁移状态"), "核对 --state-dir。已有状态目录须由 root 拥有且权限为 0700，目录需独立于新旧部署。"),
    (("MySQL 当前未运行", "FastGPT MongoDB 或 PostgreSQL 未运行"),
     "按原部署方式启动旧版与若依数据库，确认旧版页面能登录，再预检。"),
    (("待处理知识库训练",), "打开旧版知识库，处理未完成或失败的训练任务后再预检。"),
    (("单 root、单团队", "自定义系统工具"), "联系产品支持确认此客户的资源归属或自定义工具迁移方案。"),
    (("异常部门",), "在旧若依后台核对部门上级、同级重名、部门名称和账号状态，处理后重新预检。"),
    (("账号映射", "目标账号", "旧用户 ID", "后缀账号", "无效账号"),
     "按 README 附录按旧用户 ID 制作账号映射，给预检和迁移都加同一个 --account-map-file。"),
    (("模型映射",), "按 README 附录核对模型映射 JSON 文件路径及内容，再使用原命令重试。"),
    (("迁移脚本目录缺少",), "重新解压完整的迁移脚本目录，保留同一版本的全部 Python 和 JavaScript 文件。"),
    (("文件不存在", "目录不存在", "路径必须独立", "config.json"),
     "核对 --legacy 和 --target，确认是实际的部署目录。按 README 第 1 步核对缺少的文件。"),
    (("Compose", "Docker", "容器", "镜像标签", "数据库"),
     "在服务器上检查 sudo docker ps 和 sudo docker compose version。核对报错涉及的部署配置与容器状态后重试。"),
)


def show_preflight_problem(problem, *, stream=None):
    stream = sys.stdout if stream is None else stream
    message(problem, "阻塞", stream=stream)
    action = next((hint for needles, hint in PREFLIGHT_ACTIONS if any(word in problem for word in needles)),
                  "按报错中列出的路径或服务核对 README 第 1、2 步。仍失败时，把此条报错交给现场负责人。")
    print(f"  处理办法 · {action}", file=stream, flush=True)


def show_preflight(report, *, for_migration=False):
    section("迁移预检 · 只读检查")
    state = report["state_directory"]
    port = report["preview_binding"]
    disk = report["migration_disk"]
    print(f"旧版目录       {report['legacy']}\n新版目录       {report['target']}\n"
          f"若依 JAR       {report['ruoyi_jar']}\n状态目录       {state['path']}", flush=True)
    print(f"候选验收地址   http://{port['host']}:{port['port']}（{'可用' if port['available'] else '需处理'}）",
          flush=True)
    if "available_bytes" in disk:
        gib = 1024 ** 3
        print(f"备份与迁移空间 可用 {disk['available_bytes'] / gib:.2f} GiB，至少需要 {disk['required_bytes'] / gib:.2f} GiB",
              flush=True)
    section("数据与授权", minor=True)
    users = report["ruoyi_counts"]
    mapping = report["account_mapping"]
    if users is not None:
        required = users["active_users"] + users["disabled_users"] + 1
        print(f"若依账号       启用 {users['active_users']} 个，停用 {users['disabled_users']} 个，"
              f"有效部门 {users['active_departments']} 个", flush=True)
        counts = [(label, users.get(key, 0)) for key, label in (
            ("missing_active_parent", "缺少有效上级的部门"), ("unknown_user_states", "状态异常的账号"),
            ("departments_unreachable_from_root", "无法归入根层级的部门"),
            ("invalid_org_names", "名称无效的部门"), ("ambiguous_sibling_names", "同级重名组"))]
        problems = [f"{label} {count} 个" for label, count in counts if count]
        if problems:
            print("  " + " · ".join(problems), flush=True)
        if mapping["status"] == "ok":
            print(f"账号试算       可导入 {mapping['users']} 个，其中 {mapping['unassigned']} 个进待分配部门", flush=True)
        if report["target_initialized"]:
            seats = report["target_max_users"] or "不限"
            print(f"新版授权       可用席位 {seats}，本次需要 {required} 个（含 root）", flush=True)
    if report["fastgpt_counts"] is not None:
        resources = report["fastgpt_counts"]
        print(f"旧版资源       应用 {resources['apps']} 条，知识库记录 {resources['datasets']} 条，"
              f"待处理训练 {resources['dataset_trainings']} 条", flush=True)
    if mapping["status"] == "skipped":
        message("已跳过数据库盘点。安排迁移前请再运行一次完整预检。", "警告")
    show_model_routes(report.get("model_network_routes", []))
    section("预检结论", minor=True)
    for problem in report["needs_review"]:
        show_preflight_problem(problem)
    for note in report["warnings"]:
        message(note, "警告")
    for note in report["operator_confirmations"]:
        message(note, "迁移时确认")
    if report["needs_review"]:
        command = "先运行 inspect 复查" if for_migration else "重新执行本条 inspect 命令"
        message(f"有 {len(report['needs_review'])} 项阻塞。按上方提示修正后，{command}。", "错误")
    elif mapping["status"] != "skipped":
        message("预检通过。到维护窗口后按 README 第 3 步启动迁移。", "完成")


def show_model_routes(routes):
    if not routes:
        return
    section("Docker 模型网络", minor=True)
    for row in routes:
        address = f"{safe_text(row['host'])}:{row['port']}（{row['caller']}）"
        if row.get("network"):
            message(f"{address} 将使用 {safe_text(row['network'])}，保留原渠道地址。", "自动接入")
        else:
            networks = "、".join(safe_text(name) for name in row["candidates"])
            action = {"ambiguous": "多个网络有同名服务，请加 --model-network 指定正确网络。",
                      "alias_conflict": "同一网络中多个容器共用此名称，请给模型配置唯一别名。",
                      "stops_with_legacy": "该模型容器会随旧平台停机，请先改为独立部署并保留网络别名。",
                      "service_offline": "已找到模型容器，请先启动模型服务后续跑。",
                      "unconfirmed": "旧调用方与模型不在同一网络，请确认后加 --model-network。"}[row["status"]]
            message(f"{address} · {networks}。{action}", "待接入验证")


SCOPE_LABELS = {
    "datasets": "知识库", "evaluations": "评测", "modelPermissions": "模型权限",
    "permissions": "权限", "apps": "当前应用", "appVersions": "历史应用版本",
    "appTemplates": "应用模板", "total": "合计", "normalization": "旧沙盒清理",
    "legacyDebugChatCleanup": "历史调试会话清理",
}
STAT_LABELS = {
    "scanned": "扫描", "unchanged": "无需修改", "wouldUpdate": "拟更新", "wouldDelete": "拟删除",
    "missing": "缺失", "unresolved": "未解析", "conflicts": "冲突", "invalid": "无效",
    "scannedDocumentCount": "扫描", "scannedDuplicateGroupCount": "重复组",
    "duplicateDocumentCount": "重复记录", "changedDocumentCount": "待更新",
    "convertedSchemaCount": "可转换 Schema", "convertedPropertyCount": "可转换属性",
    "fixableDocumentCount": "可修复", "formatChangedDocumentCount": "格式有变化",
    "unknownDocumentCount": "未知结构", "saveApiValidationErrorDocumentCount": "存储校验失败",
    "cleanErrorDocumentCount": "清理失败", "writeBlockedDocumentCount": "写入被阻止",
    "writeErrorDocumentCount": "写入失败", "legacySkillCount": "旧技能",
    "legacyAppCount": "旧应用", "appGroupCount": "应用组", "pendingCount": "待处理",
    "sandboxPendingCount": "待处理沙盒", "orphanMatchedCount": "孤立记录",
    "orphanFailedCount": "孤立记录处理失败", "skillMatchedCount": "匹配技能",
    "appMatchedCount": "匹配应用", "failures": "失败", "errors": "错误",
    "failed": "失败", "failedCount": "失败", "invalidSamples": "无效样本",
    "normalizationBlocked": "清理被阻止",
}


def show_upgrade_preview(route, preview, path):
    section(f"升级预检 · {route}", minor=True)

    def stats(values, depth=0):
        if not isinstance(values, dict):
            return
        fields = []
        groups = []
        for key, value in values.items():
            if isinstance(value, dict):
                groups.append((key, value))
            elif key in STAT_LABELS:
                if isinstance(value, bool):
                    value = "是" if value else "否"
                elif isinstance(value, list):
                    value = len(value)
                elif not isinstance(value, int):
                    continue
                fields.append(f"{STAT_LABELS[key]} {value}")
        if fields:
            print("  " * depth + "  ".join(fields), flush=True)
        for key, value in groups:
            if key in SCOPE_LABELS:
                print("  " * depth + SCOPE_LABELS[key], flush=True)
                stats(value, depth + 1)

    if isinstance(preview, dict):
        stats(preview.get("references") or preview.get("groups") or preview)
    print(f"原始 JSON  {path}", flush=True)


FINDING_LABELS = {
    "dns_failed": "DNS 解析失败", "tcp_failed": "TCP 连接失败",
    "model_reference_unresolved": "模型引用未解析", "model_inactive_or_wrong_type": "模型停用或类型不匹配",
    "no_enabled_channel_for_model": "模型缺少已启用渠道", "workflow_model_name_changed": "工作流模型名称已变更",
    "workflow_dataset_owner_mismatch": "工作流引用了其他用户的知识库，请核对访问权限",
    "docker_model_network_pending": "Docker 模型网络待接入验证",
    "legacy_address": "仍引用旧服务地址", "legacy_image_origin": "图片仍引用旧服务地址",
    "invalid_channel_endpoint": "渠道地址格式无效", "review_relative_image_parser": "请核对代码对相对图片路径的处理",
    "request_failed": "图片请求失败", "not_image": "响应内容不是图片",
}
FINDING_FIELDS = {
    "app": "应用", "appId": "应用 ID", "version": "工作流版本", "node": "节点", "nodeId": "节点 ID",
    "dataset": "知识库", "datasetId": "知识库 ID", "collectionId": "集合 ID", "chunkId": "切片 ID",
    "channel": "渠道", "channelId": "渠道 ID", "field": "字段", "name": "引用模型", "model": "模型",
    "resolvedModel": "实际模型", "modelId": "模型 ID", "origin": "地址", "caller": "探测容器",
    "image": "图片路径", "error": "错误码",
}


def safe_text(value):
    return CONTROL_CHARS.sub(" ", str(value))


def show_compatibility(report, path):
    section("切换前兼容性体检")
    findings = report["findings"]
    channels = report["channels"]
    network = report["networkProbes"]
    images = report["imageProbes"]
    print(f"扫描应用 {report['scannedApps']} 个 · 已发布版本 {report['scannedPublishedVersions']} 个 · "
          f"模型引用 {len(report['modelReferences'])} 处", flush=True)
    print(f"模型渠道 {len(channels)} 条（启用 {sum(row['active'] for row in channels)} 条） · "
          f"网络探测 {len(network)} 组（连通 {sum(row['tcp'] == 'reachable' for row in network)} 组） · "
          f"旧图片路径 {report['legacyImagePaths']} 个（抽测通过 {sum(row['status'] == 'ok' for row in images)}"
          f"/{len(images)} 个）", flush=True)
    message(f"候选体检完成，共 {len(findings)} 项发现。", "警告" if findings else "完成")
    groups = defaultdict(list)
    for row in findings:
        groups[row["issue"]].append(row)
    for issue, rows in sorted(groups.items()):
        print("\n" + style(f"{FINDING_LABELS.get(issue, safe_text(issue))}（{len(rows)}）", "1;33", sys.stdout),
              flush=True)
        for row in rows:
            fields = [f"{label} {safe_text(row[key])}" for key, label in FINDING_FIELDS.items()
                      if row.get(key) is not None and row[key] != ""]
            print("  - " + (" · ".join(fields) or safe_text(row["scope"])), flush=True)
    print(f"\n原始 JSON  {path}", flush=True)
