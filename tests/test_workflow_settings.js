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
assert.deepEqual({...values(current.modules[0])}, {
    ...values(oldNodes[0]), keywordExpansion:false, extractLightRAGKeywords:false
});
assert.equal(values(current.modules[1]).isResponseAnswerText, false);
assert.equal(values(current.modules[1]).maxToken, undefined);
assert.equal(values(current.modules[1]).aiChatTopP, 0);
assert.equal(values(current.modules[2]).isResponseAnswerText, true);
assert.equal(values(current.modules[2]).maxToken, 1000);
assert.equal(values(current.modules[3]).code, 'original script');
assert.equal(run().fields, 0);
