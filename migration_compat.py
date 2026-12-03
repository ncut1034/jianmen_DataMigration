"""Read-only compatibility report from the isolated Glowlink deployment."""

from collections import Counter, defaultdict
import json
import re
import shutil
from urllib.parse import urlsplit

from migration_preflight import PreflightError, run


SCAN = r"""
const hex = value => value instanceof ObjectId ? value.valueOf() : String(value);
const urls = /https?:\/\/[^\s<>"'\x60\\)\]{}]+/gi;
const image = /\/api\/system\/img\/[a-f0-9]{24}(?:\.[a-z0-9]{1,12})?(?=$|[\s"'#?<>)\],])/gi;
const legacyImage = /\/api\/system\/img\//i;
const legacyCode = /https\\?\?|startsWith\(\s*['"]https?:|new\s+URL\s*\(/i;
const llmNodes = new Set(['chatNode','classifyQuestion','contentExtract','cfr','agent','tools']);
const datasetNodes = new Set(['datasetSearchNode','agent']);
const searchModels = ['rerankModel','datasetSearchExtensionModel','datasetDeepSearchModel'];
const links = [];
const imageCode = [];
const accessIssues = [];
const modelRefs = [];
const rootOwner = db.team_members.findOne({role:'owner'}, {_id:1});
const datasetOwners = Object.create(null);
db.datasets.find({type:{$ne:'folder'}}, {name:1,tmbId:1}).forEach(row => {
    datasetOwners[hex(row._id)] = {name:row.name, owner:hex(row.tmbId)};
});
let apps = 0;
let published = 0;

function scanText(value, location, code) {
    if (Array.isArray(value)) {
        value.forEach((item, index) => scanText(item, {...location, field:location.field + '.' + index}, code));
    } else if (value && typeof value === 'object' && value.constructor === Object) {
        Object.entries(value).forEach(([key, item]) =>
            scanText(item, {...location, field:location.field + '.' + key}, code));
    } else if (typeof value === 'string') {
        const text = code ? value.replace(/\\\//g, '/') : value;
        for (const match of new Set(text.match(urls) || [])) links.push({...location, url:match});
        for (const match of new Set(text.match(image) || [])) links.push({...location, image:match});
        if (code && legacyImage.test(text) && !legacyCode.test(text)) {
            imageCode.push({...location, issue:'review_relative_image_parser'});
        }
    }
}

function modelRef(location, fields, key, type) {
    const old = fields[key];
    const modelId = fields[key + 'Id'];
    if (Array.isArray(modelId) || (typeof modelId === 'string' && /^\{\{/.test(modelId))) return;
    if ([old, modelId].some(value => typeof value === 'string' && value && !/^\{\{/.test(value))) {
        modelRefs.push({...location, field:key, type, name:typeof old === 'string' ? old : null,
                        modelId:typeof modelId === 'string' ? modelId : null});
    }
}

function scanApp(app, nodes, chatConfig, version) {
    const base = {scope:'workflow', appId:hex(app._id), app:app.name, version};
    scanText(chatConfig, {...base, field:'chatConfig'}, false);
    for (const node of Array.isArray(nodes) ? nodes : []) {
        if (!node || !Array.isArray(node.inputs)) continue;
        const location = {...base, nodeId:node.nodeId, node:node.name, nodeType:node.flowNodeType};
        const inputs = Object.create(null);
        for (const input of node.inputs.filter(Boolean)) {
            inputs[input.key] = input.value;
            scanText(input.value, {...location, field:input.key || ''},
                     node.flowNodeType === 'code' && input.key === 'code');
        }
        if (llmNodes.has(node.flowNodeType) || node.inputs.some(input => input &&
            ['model','modelId'].includes(input.key) && Array.isArray(input.renderTypeList) &&
            input.renderTypeList.some(type => ['selectLLMModel','settingLLMModel'].includes(type)))) {
            modelRef(location, inputs, 'model', 'llm');
        }
        if (datasetNodes.has(node.flowNodeType)) {
            if (rootOwner && app.tmbId && hex(app.tmbId) !== hex(rootOwner._id)) {
                const selected = inputs.datasets;
                for (const item of Array.isArray(selected) ? selected : []) {
                    if (!item || !item.datasetId) continue;
                    const datasetId = hex(item.datasetId);
                    const dataset = datasetOwners[datasetId];
                    if (dataset && dataset.owner !== hex(app.tmbId)) {
                        accessIssues.push({...location, field:'datasets', datasetId, dataset:dataset.name,
                                           issue:'workflow_dataset_owner_mismatch'});
                    }
                }
            }
            for (const key of searchModels) {
                const type = key === 'rerankModel' ? 'rerank' : 'llm';
                modelRef(location, inputs, key, type);
                if (node.flowNodeType === 'agent' && inputs.agent_datasetParams) {
                    modelRef(location, inputs.agent_datasetParams, key, type);
                }
            }
        }
    }
}

db.apps.find({deleteTime:null, type:{$nin:['folder','toolFolder','hidden']}},
             {name:1,tmbId:1,modules:1,chatConfig:1}).forEach(app => {
    apps++;
    scanApp(app, app.modules, app.chatConfig, 'current');
    const version = db.app_versions.find({appId:app._id,isPublish:true},{nodes:1,chatConfig:1})
        .sort({time:-1,_id:-1}).limit(1);
    if (version.hasNext()) {
        const latest = version.next();
        published++;
        scanApp(app, latest.nodes, latest.chatConfig, hex(latest._id));
    }
});
db.datasets.find({type:{$ne:'folder'}},{name:1,vectorModel:1,vectorModelId:1,agentModel:1,
                                       agentModelId:1,vlmModel:1,vlmModelId:1}).forEach(row => {
    const base = {scope:'dataset', datasetId:hex(row._id), dataset:row.name};
    modelRef(base,row,'vectorModel','embedding');
    modelRef(base,row,'agentModel','llm');
    modelRef(base,row,'vlmModel','llm');
});
const imageText = /\/api\/system\/img\/|!\[/;
db.dataset_datas.find({$or:[{q:imageText},{a:imageText}]},{datasetId:1,collectionId:1,q:1,a:1})
    .forEach(row => {
        for (const field of ['q','a']) {
            const text = row[field];
            if (typeof text !== 'string') continue;
            const location = {scope:'chunk', datasetId:hex(row.datasetId), collectionId:hex(row.collectionId),
                              chunkId:hex(row._id), field};
            const markdown = /!\[[^\]\r\n]*\]\(\s*(?:<([^>\r\n]+)>|([^\s)\r\n]+))/g;
            let match;
            while ((match = markdown.exec(text)) !== null) {
                const target = match[1] || match[2];
                if (/^https?:\/\//i.test(target)) links.push({...location,url:target,markdownImage:true});
            }
            for (const path of new Set(text.match(image) || [])) links.push({...location,image:path});
        }
    });
const models = db.ai_models.find({scope:'system'},{model:1,type:1,isActive:1,requestUrl:1})
    .map(row => ({id:hex(row._id),name:row.model,type:row.type,active:row.isActive === true,
                  url:row.requestUrl || null}));
print(JSON.stringify({apps,published,models,modelRefs,links,imageCode,accessIssues}));
"""


CHANNEL_SQL = """
SELECT coalesce(json_agg(json_build_object(
    'id', id, 'name', to_jsonb(c)->>'name', 'status', to_jsonb(c)->'status',
    'models', to_jsonb(c)->'models', 'baseUrl', to_jsonb(c)->>'base_url') ORDER BY id), '[]'::json)
FROM public.channels AS c;
"""


PROBE = r"""
const dns = require('node:dns').promises;
const net = require('node:net');
const fs = require('node:fs');
const targets = JSON.parse(fs.readFileSync(0,'utf8'));
async function probe({host,port}) {
    let timer;
    let addresses;
    try {
        addresses = await Promise.race([
            dns.lookup(host,{all:true}),
            new Promise((_, reject) => { timer=setTimeout(() => reject({code:'ETIMEDOUT'}),2500); })
        ]);
    } catch (error) {
        return {host,port,dns:'failed',tcp:'skipped',error:error.code || 'DNS_ERROR'};
    } finally {
        clearTimeout(timer);
    }
    const attempts = addresses.slice(0,4).map(({address}) => new Promise(resolve => {
        const socket = net.createConnection({host:address,port});
        const done = code => { socket.destroy(); resolve(code); };
        socket.setTimeout(2500,() => done('ETIMEDOUT'));
        socket.once('connect',() => done(null));
        socket.once('error',error => done(error.code || 'TCP_ERROR'));
    }));
    const outcomes = await Promise.all(attempts);
    const reachable = outcomes.includes(null);
    return {host,port,dns:'ok',addresses:addresses.map(row => row.address),
            tcp:reachable ? 'reachable' : 'failed',error:reachable ? null : outcomes[0] || 'NO_ADDRESS'};
}
(async () => {
    const results = [];
    for (let i=0; i<targets.length; i+=12) {
        results.push(...await Promise.all(targets.slice(i,i+12).map(probe)));
    }
    process.stdout.write(JSON.stringify(results), () => process.exit(0));
})().catch(() => process.exit(1));
"""


def origin(value):
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme in ("http", "https") and parts.hostname:
            port = parts.port
            if port is None:
                port = 443 if parts.scheme == "https" else 80
            if port:
                return parts.scheme, parts.hostname.lower().rstrip("."), port
    except ValueError:
        pass
    return None


def display_origin(item):
    scheme, host, port = item
    return f"{scheme}://{f'[{host}]' if ':' in host else host}:{port}"


def legacy_addresses(compose, preview_host, extra_origins):
    hosts = {preview_host, "127.0.0.1", "localhost"}
    if shutil.which("ip"):
        try:
            interfaces = json.loads(run(["ip", "-j", "-4", "address", "show"], "读取服务器 IPv4 地址"))
        except (PreflightError, ValueError):
            interfaces = []
        hosts.update(address["local"] for interface in interfaces for address in interface["addr_info"])
    known = {origin(value) for value in extra_origins}
    aliases = set()
    for service, config in compose["services"].items():
        aliases.update(filter(None, (service, config.get("container_name"))))
        for mapping in config.get("ports", []):
            port = str(mapping.get("published", ""))
            if not port.isdigit() or mapping.get("protocol", "tcp") != "tcp":
                continue
            bind = mapping.get("host_ip")
            known.update(("http", host, int(port)) for host in
                         ([bind] if bind and bind not in ("0.0.0.0", "::") else hosts))
    app = compose["services"]["fastgpt"].get("environment", {})
    known.update(origin(app.get(key)) for key in
                 ("FE_DOMAIN", "FILE_DOMAIN", "STORAGE_EXTERNAL_ENDPOINT", "NEXT_PUBLIC_BASE_URL"))
    return known - {None}, aliases


def channel_models(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list):
        return []
    return sorted({model.strip() for model in value if isinstance(model, str) and model.strip()})


def probe_endpoints(container, caller, targets):
    if not targets:
        return []
    payload = json.dumps([{"host": host, "port": port} for host, port in sorted(targets)])
    timeout = 20 + 6 * ((len(targets) + 11) // 12)
    if caller == "glowlink-app":
        result = run(["docker", "exec", "-i", container(caller), "node", "-e", PROBE],
                     f"从 {caller} 探测 DNS 和 TCP", stdin=payload, timeout=timeout)
    else:
        app = container("glowlink-app")
        image = run(["docker", "inspect", "--format", "{{.Image}}", app], "识别候选 Node 镜像").strip()
        result = run(["docker", "run", "--rm", "-i", "--read-only", "--pull", "never",
                      "--network", "container:" + container(caller), "--entrypoint", "node",
                      image, "-e", PROBE], f"从候选 {caller} 探测 DNS 和 TCP",
                     stdin=payload, timeout=timeout)
    rows = json.loads(result)
    if {(row["host"], row["port"]) for row in rows} != targets or len(rows) != len(targets):
        raise PreflightError(f"候选 {caller} 的网络探测结果不完整。")
    return [dict(row, caller=caller) for row in rows]


def build_report(inventory, channels, old_origins, old_names):
    targets = defaultdict(set)
    findings = list(inventory["imageCode"]) + inventory.get("accessIssues", [])
    links = []
    channel_rows = []
    model_rows = []
    links_seen = set()

    def address(row, value, caller, *, probe=True):
        endpoint = origin(value)
        if not endpoint:
            return None
        _, host, port = endpoint
        row.update(origin=display_origin(endpoint), caller=caller, host=host, port=port)
        if endpoint in old_origins or host in old_names:
            findings.append(dict(row, issue="legacy_address"))
            return None
        if probe:
            targets[caller].add((host, port))
        return endpoint

    for channel in channels:
        row = {"scope": "channel", "channelId": channel["id"], "channel": channel["name"],
               "status": channel["status"], "models": channel_models(channel["models"])}
        active = channel["status"] in (1, "1")
        row["active"] = active
        address(row, channel["baseUrl"], "glowlink-aiproxy", probe=active)
        row["endpointSource"] = "configured" if channel["baseUrl"] else "provider_default"
        if active and channel["baseUrl"] and not row.get("origin"):
            findings.append(dict(row, issue="invalid_channel_endpoint"))
        channel_rows.append(row)
    channel_by_model = defaultdict(list)
    for channel in channel_rows:
        if channel["active"]:
            for name in channel["models"]:
                channel_by_model[name].append(channel["channelId"])

    by_id = {}
    by_name = defaultdict(list)
    for model in inventory["models"]:
        row = {"scope": "model", "modelId": model["id"], "model": model["name"],
               "type": model["type"], "active": model["active"]}
        row["channelIds"] = channel_by_model[model["name"]]
        row["route"] = "direct" if origin(model["url"]) else "aiproxy"
        address(row, model["url"], "glowlink-app", probe=model["active"])
        by_id[model["id"]] = row
        by_name[model["name"]].append(row)
        model_rows.append(row)
    model_refs = []
    for reference in inventory["modelRefs"]:
        expected = by_name[reference["name"]]
        model = (by_id.get(reference["modelId"]) if reference["modelId"]
                 else expected[0] if len(expected) == 1 else None)
        row = dict(reference, resolvedModel=model["model"] if model else None)
        if not model:
            findings.append(dict(row, issue="model_reference_unresolved"))
        elif model["type"] != row["type"] or not model["active"]:
            findings.append(dict(row, issue="model_inactive_or_wrong_type"))
        elif model["route"] == "aiproxy" and not model["channelIds"]:
            findings.append(dict(row, issue="no_enabled_channel_for_model"))
        if (model and reference["scope"] == "workflow" and reference["name"]
                and reference["name"] != model["model"]):
            findings.append(dict(row, issue="workflow_model_name_changed"))
        model_refs.append(row)

    for link in inventory["links"]:
        row = {key: value for key, value in link.items() if key != "url"}
        url = link.get("url")
        endpoint = origin(url)
        if endpoint:
            row["origin"] = display_origin(endpoint)
        signature = json.dumps(row, sort_keys=True)
        if signature in links_seen:
            continue
        links_seen.add(signature)
        if endpoint:
            address(row, url, "glowlink-app")
            if row.get("markdownImage") and (endpoint in old_origins or endpoint[1] in old_names):
                findings.append(dict(row, issue="legacy_image_origin"))
        links.append(row)
    return {"scannedApps": inventory["apps"], "scannedPublishedVersions": inventory["published"],
            "legacyOrigins": sorted(display_origin(item) for item in old_origins),
            "legacyContainerNames": sorted(old_names),
            "channels": channel_rows, "models": model_rows, "modelReferences": model_refs,
            "links": links, "findings": findings}, targets


def add_probe_findings(report, probes):
    report["networkProbes"] = probes
    results = {(row["caller"], row["host"], row["port"]): row for row in probes}
    pending = {(row["caller"], row["host"], row["port"]): row for row in report.get("dockerModelRoutes", [])
               if not row.get("network")}
    for section in ("channels", "models", "links"):
        for row in report[section]:
            probe = results.get((row.get("caller"), row.get("host"), row.get("port")))
            if not probe or row.get("active") is False:
                continue
            if probe["tcp"] != "reachable":
                key = (row["caller"], row["host"], row["port"])
                issue = ("docker_model_network_pending" if key in pending and probe["dns"] == "failed" else
                         "dns_failed" if probe["dns"] == "failed" else "tcp_failed")
                report["findings"].append(dict(row, issue=issue, error=probe.get("error")))


def image_samples(report, read_image):
    paths = sorted({row["image"] for row in report["links"] if "image" in row})
    report["legacyImagePaths"] = len(paths)
    report["imageProbes"] = []
    for path in paths[:12]:
        row = {"path": path}
        try:
            content_type, size = read_image(path)
            row.update(contentType=content_type, sampledBytes=size)
            status = "ok" if size and content_type.startswith("image/") else "not_image"
        except (PreflightError, OSError, ValueError) as exc:
            status = "request_failed"
            row["error"] = type(exc).__name__
            if hasattr(exc, "code"):
                row["httpStatus"] = exc.code
        report["imageProbes"].append(dict(row, status=status))
        if status != "ok":
            report["findings"].append({"scope": "image", "image": path, "issue": status})
    report["summary"] = dict(sorted(Counter(row["issue"] for row in report["findings"]).items()))
