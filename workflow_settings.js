// Runs inside the candidate MongoDB shell. The caller supplies one batch of
// source documents from the isolated legacy copy, plus collection and path.
const documents = db.getCollection(collection);
const report = {documents: 0, nodes: 0, fields: 0, updated: 0, linksRepaired: 0, review: []};
const obsoleteNodes = ['userGuide', 'pluginConfig']; // migrated to chatConfig
const modelKeys = ['model', 'modelId', 'rerankModel', 'rerankModelId', 'datasetSearchExtensionModel',
                   'datasetSearchExtensionModelId', 'datasetDeepSearchModel', 'datasetDeepSearchModelId'];
const aiKeys = ['temperature', 'maxToken', 'aiChatVision', 'aiChatReasoning', 'aiChatTopP',
                'aiChatStopSign', 'aiChatResponseFormat', 'aiChatJsonSchema'];
const read = (doc, path) => path.split('.').reduce((value, key) => value && value[key], doc);
const owns = (object, key) => Object.prototype.hasOwnProperty.call(object, key);
const nodeIndices = nodes => nodes.reduce((result, node, index) => {
    if (node && node.nodeId) result[node.nodeId] = owns(result, node.nodeId) ? -1 : index;
    return result;
}, Object.create(null));
const configured = item => item && owns(item, 'value');
const selectedMode = input => input.selectedType || (Array.isArray(input.renderTypeList) &&
    input.renderTypeList[input.selectedTypeIndex]);
const referencePair = value => Array.isArray(value) && value.length === 2 && typeof value[0] === 'string';
const stable = value => JSON.stringify(value, (_, entry) => {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) return entry;
    const ordered = Object.create(null);
    Object.keys(entry).sort().forEach(key => { ordered[key] = entry[key]; });
    return ordered;
});
const same = (first, second) => stable(first) === stable(second);
const opaque = value => {
    if (typeof value === 'string') return /^[0-9a-f]{32}:[0-9a-f]+:[0-9a-f]{32}$/i.test(value);
    return value && typeof value === 'object' && Object.keys(value).some(key =>
        ['$oid', '$binary', '$date', '$numberLong', '$numberDecimal'].includes(key) || opaque(value[key]));
};
const datasetDefaults = {searchMode:'embedding', usingReRank:false, datasetSearchUsingExtensionQuery:false,
                         keywordExpansion:false, extractLightRAGKeywords:false};
const datasetKeys = ['datasets', 'similarity', 'limit', 'embeddingWeight', 'enableRRF', 'rrfK', 'rerankWeight',
    'authTmbId', 'collectionFilterMatch', 'datasetSearchExtensionBg', 'datasetDeepSearch',
    'datasetDeepSearchMaxTimes', 'datasetDeepSearchBg', 'datasetSearchInput', 'userChatInput'];

for (const source of rows) {
    report.documents++;
    const id = ObjectId(source.id);
    const current = documents.findOne({_id:id});
    const currentNodes = read(current, field);
    const issue = (nodeId, key, reason) => report.review.push({
        collection:collection, documentId:source.id, appId:source.appId, app:source.name,
        nodeId:nodeId || null, field:key, reason:reason
    });
    if (!Array.isArray(currentNodes)) {
        if (source.nodes.some(node => node && !obsoleteNodes.includes(node.flowNodeType))) {
            issue(null, field, 'workflow_missing');
        }
        continue;
    }
    const nodes = currentNodes.slice();
    const sourceIndices = nodeIndices(source.nodes);
    const targetIndices = nodeIndices(nodes);
    let changed = false;
    for (const old of source.nodes) {
        if (!old || obsoleteNodes.includes(old.flowNodeType)) continue;
        const index = targetIndices[old.nodeId];
        if (!(index >= 0) || sourceIndices[old.nodeId] === -1) {
            issue(old.nodeId, field, 'node_missing_or_ambiguous');
            continue;
        }
        const node = nodes[index];
        if (old.flowNodeType !== node.flowNodeType || !Array.isArray(node.inputs) || !Array.isArray(old.inputs)) {
            issue(old.nodeId, field, 'node_structure_changed');
            continue;
        }
        report.nodes++;
        const inputs = node.inputs.slice();
        const byKey = list => list.reduce((result, input) => {
            if (input && typeof input.key === 'string') result[input.key] = owns(result, input.key) ? null : input;
            return result;
        }, Object.create(null));
        const original = byKey(old.inputs);
        const candidate = byKey(inputs);
        if (Object.values(original).includes(null) || Object.values(candidate).includes(null)) {
            issue(old.nodeId, 'inputs', 'input_ambiguous');
            continue;
        }
        let nodeChanged = false;

        function setValue(key, value, template) {
            const existing = candidate[key];
            if (existing && same(existing.value, value) && configured(existing) === (value !== undefined)) return;
            const input = Object.assign({}, existing || template, {key:key});
            if (value === undefined) delete input.value;
            else input.value = value;
            const position = inputs.indexOf(existing);
            if (position < 0) inputs.push(input);
            else inputs[position] = input;
            candidate[key] = input;
            report.fields++;
            nodeChanged = true;
        }

        const search = old.flowNodeType === 'datasetSearchNode';
        const chat = ['chatNode', 'tools'].includes(old.flowNodeType);
        const agent = old.flowNodeType === 'agent';
        const hasModel = search || chat || agent ||
            ['classifyQuestion', 'contentExtract', 'queryExtension'].includes(old.flowNodeType);
        if (search && original.userChatInput && !original.datasetSearchInput) {
            const legacy = original.userChatInput;
            const modern = candidate.datasetSearchInput;
            const value = legacy.value;
            const mode = selectedMode(legacy) || (referencePair(value) ? 'reference' :
                typeof value === 'string' ? 'textarea' : (modern && selectedMode(modern)) || 'reference');
            const normalizedMode = mode === 'input' ? 'textarea' : mode;
            if (!['reference','textarea','agentGenerated'].includes(normalizedMode) || opaque(value)) {
                issue(old.nodeId, 'userChatInput', 'review_input_value');
            } else {
                const updated = Object.assign({}, modern || candidate.userChatInput || legacy, {
                    key:'datasetSearchInput', valueType:'arrayString', selectedType:normalizedMode,
                    renderTypeList: normalizedMode === 'agentGenerated' ? ['agentGenerated','reference','textarea'] :
                        Array.from(new Set([...(modern && modern.renderTypeList || []).filter(type =>
                            ['agentGenerated','reference','textarea'].includes(type)), 'reference','textarea']))
                });
                delete updated.selectedTypeIndex;
                if (value === undefined) delete updated.value;
                else updated.value = normalizedMode === 'reference' && referencePair(value) ? [value] : value;
                if (candidate.userChatInput || !same(modern, updated)) {
                    const position = inputs.indexOf(modern || candidate.userChatInput);
                    if (position < 0) inputs.push(updated);
                    else inputs[position] = updated;
                    const obsolete = inputs.indexOf(candidate.userChatInput);
                    if (obsolete >= 0) inputs.splice(obsolete, 1);
                    delete candidate.userChatInput;
                    candidate.datasetSearchInput = updated;
                    report.fields++;
                    nodeChanged = true;
                }
            }
        }
        for (const key of Object.keys(original)) {
            const saved = original[key];
            if ((search && key === 'userChatInput' && !original.datasetSearchInput) ||
                (hasModel && modelKeys.includes(key))) continue;
            const next = candidate[key];
            const mode = selectedMode(saved);
            const upgradedToolDefault = saved.selectedType === undefined && saved.selectedTypeIndex === 0 &&
                next && next.selectedType === 'agentGenerated';
            if (mode && !upgradedToolDefault && next && Array.isArray(next.renderTypeList) &&
                next.renderTypeList.includes(mode) && (next.selectedType !== mode || owns(next, 'selectedTypeIndex'))) {
                const input = Object.assign({}, next, {selectedType:mode});
                delete input.selectedTypeIndex;
                inputs[inputs.indexOf(next)] = input;
                candidate[key] = input;
                report.fields++;
                nodeChanged = true;
            } else if (mode && next && !upgradedToolDefault && Array.isArray(next.renderTypeList) &&
                !next.renderTypeList.includes(mode) && !(key === 'fileUrlList' && mode === 'input' &&
                next.renderTypeList.includes('JSONEditor'))) {
                issue(old.nodeId, key, 'input_mode_changed');
            }
            const replyText = (old.flowNodeType === 'answerNode' && key === 'text') ||
                (['userSelect', 'formInput'].includes(old.flowNodeType) && key === 'description');
            if (replyText && typeof saved.value === 'string' && !opaque(saved.value) &&
                (!next || [undefined, 'any', 'string'].includes(next.valueType))) {
                const repaired = repairWorkflowMarkdownLinks(saved.value);
                if (!next || !same(repaired.text, next.value)) {
                    const candidateRepair = repairWorkflowMarkdownLinks(next && next.value);
                    report.linksRepaired += repaired.repairs ||
                        (candidateRepair.text === repaired.text ? candidateRepair.repairs : 0);
                    setValue(key, repaired.text, saved);
                }
                continue;
            }
            if (!configured(saved) || (next && same(saved.value, next.value))) continue;
            if (agent && key === 'agent_datasetParams' && next && next.value &&
                typeof next.value === 'object' && !Array.isArray(next.value) && !opaque(next.value)) continue;
            if (key === 'toolSetData' && node.toolConfig && !next) continue;
            if (opaque(saved.value) || (next && opaque(next.value))) {
                if (!configured(next)) issue(old.nodeId, key, 'review_input_value');
                continue;
            }
            if ((search && (datasetKeys.includes(key) || owns(datasetDefaults, key))) ||
                (chat && (aiKeys.includes(key) || key === 'isResponseAnswerText'))) {
                setValue(key, saved.value, saved);
                continue;
            }
            // Only carry over values that still use the same input schema.
            // Structure/branch/tool migrations keep their new representation.
            if (next && saved.valueType === next.valueType &&
                !['ifElseList', 'toolSetData', 'system_toolData', 'agent_datasetParams'].includes(key)) {
                setValue(key, saved.value);
            } else {
                issue(old.nodeId, key, 'input_structure_changed');
            }
        }
        if (search) {
            for (const key of Object.keys(datasetDefaults)) {
                if (configured(original[key]) && (key !== 'searchMode' || original[key].value)) continue;
                const value = datasetDefaults[key];
                setValue(key, value, {renderTypeList:['hidden'], label:'', valueType:typeof value});
            }
        }
        if (chat) {
            for (const key of aiKeys) {
                if (!configured(original[key]) && configured(candidate[key])) setValue(key, undefined);
            }
        }
        if (old.flowNodeType === 'chatNode' && !configured(original.isResponseAnswerText)) {
            setValue('isResponseAnswerText', true, {renderTypeList:['hidden'], label:'', valueType:'boolean'});
        }
        if (agent) {
            const sourceData = configured(original.agent_datasetParams) && original.agent_datasetParams.value;
            const targetData = configured(candidate.agent_datasetParams) && candidate.agent_datasetParams.value;
            if (targetData && typeof targetData === 'object' && !Array.isArray(targetData) && !opaque(targetData)) {
                const params = Object.assign({}, targetData);
                for (const key of [...Object.keys(datasetDefaults), ...datasetKeys]) {
                    if (sourceData && owns(sourceData, key) && !opaque(sourceData[key])) params[key] = sourceData[key];
                    else if (!sourceData && configured(original[key]) && !opaque(original[key].value)) {
                        params[key] = original[key].value;
                    } else if (key === 'keywordExpansion' || key === 'extractLightRAGKeywords') params[key] = false;
                }
                setValue('agent_datasetParams', params);
            } else {
                for (const key of ['keywordExpansion', 'extractLightRAGKeywords']) {
                    if (!configured(original[key])) {
                        setValue(key, false, {renderTypeList:['hidden'], label:'', valueType:'boolean'});
                    }
                }
            }
        }
        const catchErrorChanged = typeof old.catchError === 'boolean' && old.catchError !== node.catchError;
        if (nodeChanged || catchErrorChanged) {
            nodes[index] = Object.assign({}, node, {inputs:inputs});
            if (catchErrorChanged) {
                nodes[index].catchError = old.catchError;
                report.fields++;
            }
            changed = true;
        }
    }
    if (changed) {
        const filter = {_id:id, $expr:{$eq:[`$${field}`, {$literal:currentNodes}]}};
        const result = documents.updateOne(filter, {$set:{[field]:nodes}}, {writeConcern:{w:'majority'}});
        if (result.modifiedCount !== 1 || !same(read(documents.findOne({_id:id}), field), nodes)) {
            throw Error('Workflow changed while preserving settings');
        }
        report.updated++;
    }
}
print(JSON.stringify(report));
