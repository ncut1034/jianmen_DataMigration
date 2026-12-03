const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const script = fs.readFileSync(path.join(__dirname, '..', 'workflow_settings.js'), 'utf8');
const input = (key, value) => ({key, valueType:typeof value, ...(value === undefined ? {} : {value})});
const node = (nodeId, flowNodeType, entries) => ({nodeId, flowNodeType,
    inputs:Object.entries(entries).map(([key, value]) => input(key, value))});
const values = item => Object.fromEntries(item.inputs.map(({key, value}) => [key, value]));

const oldNodes = [
    node('search', 'datasetSearchNode', {searchMode:'fullTextRecall', usingReRank:true,
        datasetSearchUsingExtensionQuery:false, collectionFilterMatch:'{"$and":[{"source":"manual"}]}'}),
    node('hidden', 'chatNode', {isResponseAnswerText:false, maxToken:undefined, aiChatTopP:0}),
    node('visible', 'chatNode', {isResponseAnswerText:true, maxToken:1000}),
    node('other', 'code', {code:'original script'})
];
const current = {modules:[
    node('search', 'datasetSearchNode', {searchMode:'mixedRecall', usingReRank:false,
        datasetSearchUsingExtensionQuery:true, keywordExpansion:true, extractLightRAGKeywords:true}),
    node('hidden', 'chatNode', {isResponseAnswerText:true, maxToken:1200, aiChatTopP:0.7}),
    node('visible', 'chatNode', {isResponseAnswerText:false}),
    node('other', 'code', {code:'candidate script'})
]};
oldNodes[0].inputs.push({key:'userChatInput', renderTypeList:['reference','textarea'], selectedTypeIndex:1,
    valueType:'string', value:'查找 {{test.data}}'});
current.modules[0].inputs.push({key:'datasetSearchInput', renderTypeList:['reference','textarea'],
    selectedType:'reference', valueType:'arrayString', value:[]});
oldNodes.push(node('search-reference', 'datasetSearchNode', {}));
oldNodes[4].inputs.push({key:'userChatInput', renderTypeList:['reference','textarea'], selectedTypeIndex:0,
    valueType:'string', value:['start','userChatInput']});
current.modules.push(node('search-reference', 'datasetSearchNode', {}));
current.modules[4].inputs.push({...oldNodes[4].inputs[0]});
oldNodes[3].inputs.push({key:'query', renderTypeList:['reference','textarea'], selectedTypeIndex:1,
    valueType:'string', value:'manual'});
current.modules[3].inputs.push({...oldNodes[3].inputs[1], selectedTypeIndex:0});

const run = () => {
    let report;
    vm.runInNewContext(script, {
        collection:'apps', field:'modules', rows:[{id:'fixture', nodes:oldNodes}], ObjectId:id => id,
        db:{getCollection:() => ({findOne:() => current, updateOne:(_, update) => {
            current.modules = update.$set.modules;
            return {modifiedCount:1};
        }})},
        print:line => { report = JSON.parse(line); }
    });
    return report;
};

assert.equal(run().updated, 1);
const {userChatInput, ...savedSearch} = values(oldNodes[0]);
assert.deepEqual({...values(current.modules[0])}, {
    ...savedSearch, datasetSearchInput:userChatInput, keywordExpansion:false, extractLightRAGKeywords:false
});
assert.equal(current.modules[0].inputs.find(({key}) => key === 'datasetSearchInput').selectedType, 'textarea');
const reference = current.modules[4].inputs.find(({key}) => key === 'datasetSearchInput');
assert.equal(reference.selectedType, 'reference');
assert.equal(JSON.stringify(reference.value), '[["start","userChatInput"]]');
assert.equal(current.modules[3].inputs.find(({key}) => key === 'query').selectedType, 'textarea');
assert.equal(values(current.modules[1]).isResponseAnswerText, false);
assert.equal(values(current.modules[1]).maxToken, undefined);
assert.equal(values(current.modules[1]).aiChatTopP, 0);
assert.equal(values(current.modules[2]).isResponseAnswerText, true);
assert.equal(values(current.modules[2]).maxToken, 1000);
assert.equal(values(current.modules[3]).code, 'original script');
assert.equal(run().fields, 0);
