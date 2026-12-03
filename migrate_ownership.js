// The candidate is isolated. Update each batch and its effective ACL atomically.
const session = db.getMongo().startSession();
try {
    session.startTransaction({writeConcern:{w:'majority'}});
    const candidate = session.getDatabase(db.getName());
    const teamId = ObjectId(plan.teamId);
    const acl = candidate.resource_permissions;
    let updated = 0;
    for (const row of plan.rows) {
        const resourceId = ObjectId(row.id);
        const tmbId = ObjectId(row.owner);
        const resources = candidate.getCollection(row.collection);
        const query = {_id:resourceId,teamId};
        const current = resources.findOne(query, {name:1,tmbId:1,inheritPermission:1});
        if (!current || ![row.oldName,row.name].includes(current.name)) throw Error('Candidate resource changed');

        const set = {name:row.name,tmbId};
        if (row.independent) set.inheritPermission = false;
        if (resources.updateOne(query, {$set:set}).matchedCount !== 1) throw Error('Resource missing');

        const key = {teamId,resourceId,resourceType:row.collection === 'apps' ? 'app' : 'dataset'};
        const expected = Object.create(null);
        expected[row.owner] = 0xffffffff;
        for (const member of row.folderReaders) expected[member] = 0x40000000;
        const existing = acl.find(key).toArray();
        const members = Object.keys(expected);
        const exact = existing.length === members.length && members.every(member => existing.some(item =>
            !item.groupId && !item.orgId && item.tmbId && item.tmbId.valueOf() === member &&
            item.permission === expected[member]));
        if (!exact) {
            acl.deleteMany(key);
            acl.insertMany(members.map(member => Object.assign({}, key, {
                tmbId:ObjectId(member),permission:expected[member]
            })));
        }
        updated++;
    }
    session.commitTransaction();
    print(JSON.stringify(updated));
} finally {
    session.endSession();
}
