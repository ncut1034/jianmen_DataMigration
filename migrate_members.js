/* Mongo shell. The host sends the migration plan on stdin, containing hashed passwords only. */
(function () {
    const connection = db.getMongo();
    const session = connection.startSession();
    const now = new Date();

    try {
        session.startTransaction({writeConcern: {w: 'majority'}});
        const candidate = session.getDatabase(db.getName());
        const teamId = ObjectId(plan.teamId);
        const rootId = ObjectId(plan.rootId);
        if (!candidate.teams.findOne({_id: teamId, ownerId: rootId}) ||
            !candidate.team_members.findOne({teamId: teamId, userId: rootId, role: 'owner'})) {
            throw new Error('Root team ownership verification failed');
        }
        const verifyCounts = () => {
            if (candidate.users.countDocuments({}) !== plan.users.length + 1 ||
                candidate.team_members.countDocuments({teamId: teamId}) !== plan.users.length + 1 ||
                candidate.team_orgs.countDocuments({teamId: teamId}) !== plan.departments.length + 1 ||
                candidate.team_org_members.countDocuments({teamId: teamId}) !== plan.users.length) {
                throw new Error('Account or organization count verification failed');
            }
        };
        const receipt = candidate.jianmen_migration_receipts.findOne({_id: plan.receipt._id});
        if (receipt) {
            if (receipt.signature !== plan.receipt.signature) throw new Error('Account plan changed');
            verifyCounts();
            session.commitTransaction();
            print('MIGRATION_MEMBERS_OK');
            return;
        }
        if (candidate.users.countDocuments({}) !== 1) {
            throw new Error('Expected a clean account import candidate');
        }

        const rootOrgs = candidate.team_orgs.find({teamId: teamId, path: ''}).toArray();
        if (rootOrgs.length > 1) throw new Error('Ambiguous organization root');
        const root = rootOrgs[0] || {
            _id: ObjectId(), teamId: teamId, path: '', pathId: ObjectId().valueOf(),
            name: 'ROOT', updateTime: now
        };
        if (!rootOrgs.length) candidate.team_orgs.insertOne(root);
        if (candidate.team_orgs.countDocuments({teamId: teamId}) !== 1) {
            throw new Error('Candidate already contains organization departments');
        }

        const deptMap = Object.create(null);
        for (const dept of plan.departments) {
            const parent = dept.parent ? deptMap[dept.parent] : root;
            if (!parent) throw new Error('Invalid department hierarchy');
            const child = {
                _id: ObjectId(), teamId: teamId, name: dept.name, updateTime: now,
                pathId: ObjectId().valueOf(),
                path: parent.pathId ? parent.path + '/' + parent.pathId : parent.path
            };
            candidate.team_orgs.insertOne(child);
            deptMap[dept.id] = child;
        }

        const users = [];
        const members = [];
        const assignments = [];
        for (const account of plan.users) {
            const userId = ObjectId();
            const memberId = ObjectId();
            users.push({
                _id: userId, username: account.username, password: account.digest,
                status: account.status, timezone: 'Asia/Shanghai', language: 'zh-CN',
                createTime: now, passwordUpdateTime: now, lastLoginTmbId: memberId,
                meta: {jianmenLegacy: account.legacy}
            });
            members.push({
                _id: memberId, teamId: teamId, userId: userId, name: account.name,
                avatar: '/imgs/avatar/BlueAvatar.svg', status: account.status, createTime: now
            });
            assignments.push({teamId: teamId, orgId: deptMap[account.org]._id, tmbId: memberId});
        }
        if (users.length) {
            candidate.users.insertMany(users);
            candidate.team_members.insertMany(members);
            candidate.team_org_members.insertMany(assignments);
        }
        verifyCounts();
        candidate.jianmen_migration_receipts.insertOne(plan.receipt);
        session.commitTransaction();
        print('MIGRATION_MEMBERS_OK');
    } catch (error) {
        session.abortTransaction();
        print('MIGRATION_MEMBERS_ERROR');
        quit(1);
    } finally {
        session.endSession();
    }
})();
