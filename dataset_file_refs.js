// Executed by the Mongo shell. This changes references only. The files and
// migration logs must survive both directions of the migration.
const collections = db.dataset_collections;
const hexId = /^[0-9a-f]{24}$/i;
const idText = value => value instanceof ObjectId ? value.valueOf() : String(value);

if (typeof changes !== 'undefined') {
    const session = db.getMongo().startSession();
    try {
        session.startTransaction({writeConcern: {w: 'majority'}});
        const rows = session.getDatabase(db.getName()).dataset_collections;
        const result = rows.bulkWrite(changes.map(change => ({
            updateOne: {
                filter: {
                    _id: ObjectId(change.id), datasetId: ObjectId(change.datasetId),
                    teamId: ObjectId(change.teamId), type: 'file',
                    fileId: change.wasObjectId ? ObjectId(change.from) : change.from
                },
                update: {$set: {fileId: change.to}}
            }
        })));
        if (result.matchedCount !== changes.length) {
            throw Error('Collection references changed after inspection');
        }
        session.commitTransaction();
        print(JSON.stringify(result.matchedCount));
    } finally {
        session.endSession();
    }
} else {
    const plan = {changes: [], issues: []};
    const files = db.getCollection('dataset.files');
    const chunks = db.getCollection('dataset.chunks');
    const projection = {type: 1, fileId: 1, teamId: 1, datasetId: 1};
    const filter = forward ? {type: 'file'} : {
        $or: [{type: 'file'}, {fileId: {$exists: true, $nin: [null, '']}}]
    };
    collections.find(filter, projection).forEach(row => {
        const id = idText(row._id);
        const ref = idText(row.fileId || '');
        const wasObjectId = row.fileId instanceof ObjectId;
        const isGridFS = (wasObjectId || typeof row.fileId === 'string') && hexId.test(ref);
        const issue = reason => plan.issues.push({id, reason});

        if (!forward && isGridFS) {
            if (!files.findOne({_id: ObjectId(ref)}, {_id: 1})) issue('Missing GridFS file');
            return;
        }
        if (forward && !isGridFS) return;
        if (row.type !== 'file' || typeof row.fileId !== 'string' && !wasObjectId) {
            issue('Unsupported file reference');
            return;
        }
        const logs = db.dataset_migration_logs.find({
            resourceId: row._id, resourceType: 'collection', status: 'completed'
        }).toArray();
        if (forward && !logs.length) return; // Leave it for initv4143.
        const matches = logs.filter(log => {
            const source = log.sourceStorage || {};
            const target = log.targetStorage || {};
            return idText(log.teamId) === idText(row.teamId)
                && idText(log.datasetId) === idText(row.datasetId)
                && source.type === 'gridfs' && source.bucketName === 'dataset'
                && typeof source.fileId === 'string' && hexId.test(source.fileId)
                && target.type === 's3' && typeof target.key === 'string' && !!target.key
                && (forward ? source.fileId.toLowerCase() === ref.toLowerCase() : target.key === ref);
        });
        if (matches.length !== 1) {
            issue('Missing or ambiguous GridFS to S3 mapping');
            return;
        }
        const {sourceStorage, targetStorage} = matches[0];
        const gridfsId = ObjectId(sourceStorage.fileId);
        const file = files.findOne({_id: gridfsId}, {length: 1, chunkSize: 1, 'metadata.teamId': 1});
        if (!file || idText(file.metadata && file.metadata.teamId) !== idText(row.teamId)
            || Number(file.length) !== Number(sourceStorage.fileSize)
            || Number(file.length) !== Number(targetStorage.fileSize)) {
            issue('GridFS file ownership or size does not match migration log');
            return;
        }
        const size = Number(file.length);
        const chunkSize = Number(file.chunkSize);
        let remaining = size;
        let index = 0;
        let valid = Number.isSafeInteger(size) && size >= 0
            && Number.isSafeInteger(chunkSize) && chunkSize > 0;
        chunks.find({files_id: gridfsId}, {_id: 0, n: 1, data: 1}).sort({n: 1}).forEach(chunk => {
            const expected = Math.min(remaining, chunkSize);
            if (chunk.n !== index++ || expected <= 0 || chunk.data.length() !== expected) valid = false;
            remaining -= expected;
        });
        if (!valid || remaining !== 0) {
            issue('GridFS chunks do not reconstruct the file');
            return;
        }
        plan.changes.push({
            id, teamId: idText(row.teamId), datasetId: idText(row.datasetId), wasObjectId,
            from: ref, to: forward ? targetStorage.key : sourceStorage.fileId, size
        });
    });
    print(JSON.stringify(plan));
}
