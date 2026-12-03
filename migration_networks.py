"""Keep Docker model service names reachable across isolated Compose projects."""

import json
import re

from migration_preflight import PreflightError, run


CALLERS = {"glowlink-app": "fastgpt", "glowlink-aiproxy": "aiproxy"}
OVERLAY = "jianmen-model-networks.json"
COMPOSE_LINE = '  docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" "$@"'
PATCHED_LINES = ('  local model_network_files=()\n'
                 f'  if [ -f "{OVERLAY}" ]; then\n'
                 f'    model_network_files=(-f "{OVERLAY}")\n'
                 '  fi\n'
                 '  docker compose -f "$COMPOSE_FILE" "${model_network_files[@]}" --env-file "$ENV_FILE" "$@"')


def patched_run_script(script):
    lines = script.splitlines(keepends=True)
    if lines.count(COMPOSE_LINE + "\n") != 1:
        raise PreflightError("新版 run.sh 的 Compose 启动方式未适配模型网络，请联系产品支持。")
    lines[lines.index(COMPOSE_LINE + "\n")] = PATCHED_LINES + "\n"
    return "".join(lines)


def network_overlay(routes, compose):
    networks = {}
    services = {}
    reserved = set(compose["networks"])
    for index, name in enumerate(sorted({row["network"] for row in routes if row.get("network")}), 1):
        key = f"jianmen_model_{index}"
        while key in reserved:
            key += "_"
        reserved.add(key)
        networks[key] = {"name": name, "external": True}
        for caller in sorted({row["caller"] for row in routes if row.get("network") == name}):
            current = compose["services"][caller].get("networks", {})
            if any(compose["networks"][item].get("external") and compose["networks"][item]["name"] == name
                   for item in current):
                continue
            services.setdefault(caller, {"networks": {}})["networks"][key] = {}
    used = {key for service in services.values() for key in service["networks"]}
    return {"services": services, "networks": {key: networks[key] for key in sorted(used)}}


def model_endpoints(services, database):
    from migration_compat import CHANNEL_SQL, origin

    def running(service):
        row = services.get(service, {})
        return row["container"] if row.get("state") == "running" else None

    endpoints = set()
    pg = running("aiproxy_pg")
    if pg:
        raw = run(["docker", "exec", "-i", pg, "sh", "-ec",
                   'export PGPASSWORD="$POSTGRES_PASSWORD"; exec psql -X -w -U "$POSTGRES_USER" '
                   '-d "$POSTGRES_DB" -At -v ON_ERROR_STOP=1'], "读取旧 AIProxy 渠道地址", stdin=CHANNEL_SQL)
        for row in json.loads(raw):
            endpoint = origin(row["baseUrl"])
            if endpoint and row["status"] in (1, "1"):
                endpoints.add(("glowlink-aiproxy", endpoint[1], endpoint[2]))
    mongo = running("mongo")
    if mongo:
        query = """print(JSON.stringify(db.system_models.find({'metadata.isActive':true},
            {_id:0,'metadata.requestUrl':1,requestUrl:1}).map(row=>row.requestUrl||row.metadata.requestUrl||null)));"""
        raw = run(["docker", "exec", mongo, "sh", "-ec",
                   'exec mongo --quiet -u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" '
                   '--authenticationDatabase admin "$1" --eval "$2"', "mongo", database, query],
                  "读取旧平台直连模型地址")
        for url in json.loads(raw.strip().splitlines()[-1]):
            endpoint = origin(url)
            if endpoint:
                endpoints.add(("glowlink-app", endpoint[1], endpoint[2]))
    return sorted(endpoints)


def container_networks():
    template = '{{.Name}}\t{{.State.Running}}\t{{json .NetworkSettings.Networks}}'
    containers = run(["docker", "ps", "-aq"], "盘点 Docker 网络的容器").splitlines()
    result = {}
    for start in range(0, len(containers), 100):
        raw = run(["docker", "inspect", "--type", "container", "--format", template,
                   *containers[start:start + 100]], "读取 Docker 网络别名")
        for line in raw.splitlines():
            name, running, networks = line.split("\t", 2)
            result[name.lstrip("/")] = {"running": running == "true", "networks": json.loads(networks) or {}}
    return result


def configured_networks(compose):
    networks = compose["networks"]
    return {caller: [networks[key]["name"] for key in compose["services"][caller].get("networks", {})
                     if networks[key].get("external")] for caller in CALLERS}


def validate_requested_networks(requested):
    if requested:
        if any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name) or name in ("bridge", "host", "none")
               for name in requested):
            raise PreflightError("--model-network 需要本机用户定义的 Docker 网络名称。")
        run(["docker", "network", "inspect", "--format", "{{.Name}}", *requested],
            "核对 --model-network 指定的 Docker 网络")


def plan_routes(endpoints, containers, callers, stopping, requested=(), configured=None, previous=()):
    if any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name) for name in requested):
        raise PreflightError("--model-network 需要本机 Docker 网络名称。")
    configured = configured or {}
    saved = {(row["caller"], row["host"], row["port"]): row for row in previous if row.get("network")}
    registered = {}
    for name, info in containers.items():
        for network, endpoint in info["networks"].items():
            if network in ("bridge", "none", "host"):
                continue
            aliases = {name, *(endpoint.get("Aliases") or []), *(endpoint.get("DNSNames") or [])}
            for alias in aliases:
                registered.setdefault((network, alias.lower().rstrip(".")), {})[name] = info["running"]

    rows = []
    for caller, host, port in endpoints:
        live = {}
        old = callers.get(caller)
        existing = set(containers.get(old, {}).get("networks", {}))
        known = []
        stops = False
        running_provider = False
        alias_conflict = False
        shared = set(configured.get(caller, ()))
        for (network, alias), providers in registered.items():
            if host != alias or (network not in existing | shared | set(requested) and "." in host):
                continue
            known.append(network)
            # An alias must identify one running model container that survives maintenance.
            eligible = {name for name, running in providers.items() if running}
            stops = stops or bool(set(providers) & stopping)
            running_provider = running_provider or bool(eligible - stopping)
            alias_conflict = alias_conflict or len(eligible - stopping) > 1
            if len(eligible) == 1 and eligible.isdisjoint(stopping):
                live[network] = next(iter(eligible))
        last_route = saved.get((caller, host, port), {})
        prior = last_route.get("network")
        selected = (set(live) & set(requested) or set(live) & shared or set(live) & existing or set(live) & {prior})
        if selected and len({live[name] for name in selected}) == 1:
            network = min(selected)
            rows.append(dict(caller=caller, host=host, port=port, network=network, provider=live[network]))
        elif not selected and prior and last_route["provider"] not in stopping and (not requested or prior in requested):
            # Preserve a confirmed route through a temporary provider outage; actual probes decide readiness.
            rows.append(last_route)
        elif known:
            rows.append(dict(caller=caller, host=host, port=port, candidates=sorted(set(known)),
                             status=("ambiguous" if len(selected) > 1 else "alias_conflict" if alias_conflict else
                                     "unconfirmed" if running_provider else
                                     "stops_with_legacy" if stops else "service_offline")))
    for caller in CALLERS:
        attached = {row["network"] for row in rows if row["caller"] == caller and row.get("network")}
        attached.update(configured.get(caller, ()))
        for row in rows:
            if row["caller"] != caller or not row.get("network"):
                continue
            providers = {name for network in attached for name, running in
                         registered.get((network, row["host"]), {}).items() if running and name not in stopping}
            if len(providers) > 1:
                raise PreflightError(f"{caller} 同时接入模型网络后，{row['host']} 会指向多个容器。"
                                     "请为模型配置唯一 Docker 网络别名后再迁移。")
    return rows
