# 剑门 4.11.1 → 剑门 4.16.2 离线迁移

适用于旧版剑门的 4.11.1 容器和若依单体版部署。脚本迁移若依账户及部门层级、知识库及原文件、向量、智能体和工作流，并沿用旧 AIProxy 模型渠道。现场人员可以在服务器的交互式 SSH 终端全程操作，浏览器可在同一局域网的另一台电脑上。

## 交付物与环境

| 交付物 | 用途 |
| --- | --- |
| 本目录的 `migrate.py`、`migration_preflight.py`、`migration_runtime.py`、`migrate_members.js`、`dataset_file_refs.js` | 保持在同一目录，运行入口是 `migrate.py` |
| `offline/jianmen-migration-images-linux-amd64.tar.gz` 和同目录的 `SHA256SUMS` | 迁移专用镜像，随迁移脚本一同交付 |
| 剑门 4.16.2 完整离线部署包 | 安装正式新版，含部署配置、`run.sh`、`prepare-images.sh`、`nginx/` 和新版镜像 |
| 客户可用的 剑门 产品授权 | 在客户服务器上完成新版激活，席位须覆盖迁移的有效及停用账号与 root |

客户服务器需要 Linux、可用的本机 Docker Engine 和 Docker Compose 插件（支持 `docker compose config --format json`、`up --pull never`）、Python 3.7 或更高版本、`rsync`、Bash、systemd 和常见 Linux 基础命令。使用 root 或 sudo。旧若依沿用当前可运行的 Java 环境。数据库客户端、MinIO 客户端和执行 JS 的运行时来自已有镜像，宿主机无需安装 Node.js 或数据库客户端。

迁移脚本只用 Python 标准库，无需 `pip`、在线软件源或镜像仓库。系统工具如有缺失，出场前按客户系统及 CPU 架构准备离线安装包及其依赖。当前附带的 5 个迁移镜像均为 **linux/amd64（x86_64）**。ARM 或其他架构须在出场前准备并验证同架构的完整镜像。预检会列出缺失或架构不符的镜像。

| 目录 | 默认位置 |
| --- | --- |
| 旧 剑门 部署 | `/RAG`，含 `docker-compose.yml`、`config.json`、`data/` |
| 旧若依部署 | `/RAG/ry`，含 `ruoyi-admin.jar`、`docker-compose-mysql.yml`、`data/` |
| 新版部署 | `/opt/jianmen-deploy` |
| 冷备、状态和验收报告 | `/opt/jianmen-migration-state` |

冷备和状态目录要与新版部署在同一文件系统，且独立于新旧部署目录。首次运行至少预留旧 剑门 与 MySQL 数据实际磁盘占用总量的 4 倍再加 1 GiB。导入镜像也需要 Docker 存储空间。失败的候选保留后，重试还需额外空间。

## 1. 导入镜像并激活新版

保持旧 剑门、旧若依及其数据库运行。把新版离线部署包（提前准备好所有新版剑门镜像并放到`.env` 同目录下images文件夹内）解压到目标目录，确保隐藏文件 `.env` 和 `.images` 一并带入。以下命令使用默认目录。


```bash
cd /opt/jianmen-deploy
sudo bash prepare-images.sh --offline 
```

新版部署包的 `run.sh` 如果还使用 `compose up -d --remove-orphans`，将其启动命令显式设为仅用本机镜像。下列命令适用于当前配套部署模板，可重复执行。确认 `grep` 找到启动行后再启动。

```bash
sudo sed -i 's/^[[:space:]]*compose up -d --remove-orphans[[:space:]]*$/  compose up -d --remove-orphans --pull never/' run.sh
grep -nF 'compose up -d --remove-orphans --pull never' run.sh
```

在新版 `.env` 中将 `GLOWLINK_PORT` 设为与旧版及验收端口均不冲突的端口，例如 `8080`。启动时选客户浏览器可访问的服务器局域网 IP。这个端口也是迁移后的正式端口。回滚保留期结束后，如需切换到 `80`，请确认端口空闲再修改并重启。

```bash
sudo bash run.sh up
```

在新版页面按产品离线授权流程激活，并确认授权有效。此时新版只做初始化及激活，保留默认 root 和初始团队。迁移脚本会读取本机已激活的授权，候选环境无需另填授权文件。打开新版首页时自动生成的默认隐藏“首页聊天”和默认门户设置允许通过预检。聊天记录、自定义门户、其他应用、额外账号和模型渠道会阻止迁移。

回到迁移脚本目录，核对并导入迁移镜像。导入后保留镜像的原始标签，旧版已有的镜像也要保留。

```bash
cd offline
sha256sum -c SHA256SUMS
sudo docker image load -i jianmen-migration-images-linux-amd64.tar.gz
cd ..
```

补充包中的镜像只用于候选环境的中间升级阶段。升级请求由相应版本的应用容器接收，脚本负责发请求，数据转换发生在应用和候选数据库中。

| 镜像 | 迁移阶段的用途 |
| --- | --- |
| `glowlink:v4.14.8.2-update-20260617` | 运行 4.13/4.14 的数据转换，包括 GridFS 文件转 MinIO、历史分享和聊天反馈 |
| `glowlink:4.15.4-202608011` | 检查会话索引与重复数据，兼容历史工作流结构，运行 4.15 的升级处理 |
| `jianmen-sandbox:v4.14.8`、`jianmen-plugin:v0.5.4`、`aiproxy:v0.3.5` | 为 4.14 应用提供该阶段使用的沙盒、插件和模型代理服务 |

正式 4.16.2 和回滚后的旧版使用各自部署定义的镜像。脚本在切换或回滚时清理候选容器和网络，本机的迁移镜像继续保留供重试。确认没有其他部署引用、也无需再次迁移后，可以手工移除这 5 个标签。

## 2. 运行预检

在迁移脚本目录执行。

```bash
sudo python3 migrate.py inspect
```

预检不修改业务数据。检查输出的 `needs_review`、授权席位、源数据盘点、镜像和磁盘。预检通过退出码为 `0`，有待处理项为 `2`，命令执行失败为 `1`。`operator_confirmations` 中的重名提示会在迁移时再次确认后缀规则。若仍有无法映射的账号，按旧用户 ID 指定新账号后重试。

```json
{
  "1024": "u001234_1024"
}
```

将映射保存为 UTF-8 JSON 文件，并在 `migrate` 命令中传入 `--account-map-file /实际路径/账号映射.json`。新版账号规则会在停机前校验。

## 3. 创建隔离候选并验收

确认维护窗口已开始。从交互式终端运行下面的命令，将示例 IP 换成客户服务器实际的局域网 IPv4 地址。

```bash
sudo python3 migrate.py migrate --preview-host 192.168.1.199 --preview-port 18080
```

脚本默认仅绑定本机 `127.0.0.1:18080`。从局域网浏览器验收时，明确指定服务器 IP，并在防火墙上只允许验收网段访问该 TCP 端口。候选地址是临时 HTTP 地址，维护窗口内使用。

终端列出每个需要操作员决定的步骤。提示显示“回车/1”时，直接回车采用默认方案。停机、正式切换、正式验收和回滚需要输入 `1` 确认，直接回车会留在当前提示。输入 `2` 暂停，可以用相同参数恢复。输错会重新提示。脚本收到选择后会立即打印确认信息。

确认停机后，脚本暂停新旧服务，记录旧服务的运行和自启动状态，创建并校验冷备，再从冷备副本构建候选。旧业务数据在停机期间保持冻结。升级接口预检通过后会自动应用，账号导入也会按已确认的方案执行。

账号统一初始密码默认是 `Jianmen2026`，也可现场输入其他密码。长度为 8–15 位，必须有大写英文字母、小写英文字母和数字。可选特殊字符以终端提示为准。输入自定义密码后需要再输一次，确认时空回车会继续等待。

若依内置超级管理员（`sys_user.user_id=1`，通常叫 `admin`）不导入，也不占迁移账号席位。新版保留 root 管理入口，旧资源归 root 管理，由 root 或管理员按验收后的分配方案授权。纯数字账号加小写 `u`，保留前导零。冲突时保留原带字母的账号，数字账号按确认规则追加 `_旧用户ID`。找不到旧部门的账号归入“待分配”。

终端打印隔离验收链接和 `accounts.csv` 路径后，会等待切换决定。在局域网浏览器访问终端给出的地址，例如 `http://192.168.1.199:18080`。逐项核对以下内容，再决定是否切换。

- 用新版 root 和迁移账号样本登录，核对数量、账号映射、启停状态及部门树。
- 用 root 打开各知识库及代表性集合详情，抽测数据卡、原文件下载和历史图片。
- 验证旧模型渠道的对话与嵌入调用、已有知识库检索、代表性智能体及工作流。
- 抽测普通用户和 root 的权限。需要修改资源权限时，在正式环境按分配方案处理。

迁移本身可以在断网时完成。模型调用、知识库检索和工作流运行依赖原渠道或节点配置的服务能从客户局域网访问。旧配置如果指向公网服务，迁移会保留配置，现场须先解决模型或节点的可达性再验收。候选仅用于核对，保持只读操作，避免创建业务数据，因为验收的候选数据将进入正式环境。

## 4. 正式切换与旧版归档

候选验收通过后，在切换提示处输入 `1`。脚本会停止候选，将验收通过的数据移入正式部署目录，并自动执行新版 `run.sh up`。若启动脚本提示选网卡，选与初次启动时相同的客户局域网 IP。此后通过正式地址验收，例如 `http://192.168.1.199:8080`。核对正式地址的授权、登录、文件下载、模型及工作流后，在验收提示处输入 `1`。

旧服务处于停机状态，冷备和旧部署可作为回滚依据。正式验收并结束客户约定的回滚保留期后，再按运维流程转存旧版和冷备。回滚保留期内，旧版目录、镜像、部署配置和迁移状态目录需保留在原处。状态目录包含账号对照、授权和连接配置等敏感数据，归档时限制访问。

## 5. 中断、重试与回滚

- 候选验收不通过时，在提示处选 `2` 暂停，再用同一状态目录运行回滚。暂停会保留当前状态和已就绪的候选，旧服务由回滚命令恢复。
- 切换前遇到可修复问题，可用相同的部署路径、状态目录及验收地址重新执行 `migrate`。脚本会在校验一致后自动复用已有冷备。已经就绪的候选可以继续验收。切换已开始且正式启动失败时，按终端提示执行回滚。
- 正式环境已启动但还未完成验收时，用同一命令恢复正式验收。已经结束或已回滚的迁移如需重新开始，保留旧状态目录，另用新的 `--state-dir` 重新预检、备份和迁移。

```bash
sudo python3 migrate.py rollback
```

在回滚提示处输入 `1`。脚本恢复旧服务的运行及自启动状态。如果旧版文件引用需要从 MinIO 路径恢复为 GridFS，脚本会先核对历史映射及 GridFS 原文件，再单独请求确认。正式新版曾写入的数据随新版副本归档在状态目录的 `rolled-back-data-*` 中，回滚后它们不会出现在旧版。回滚完成后在旧地址验证若依登录、知识库详情和原文件下载。

使用非默认目录时，对 `inspect` 和 `migrate` 指定相同的部署路径，并为 `migrate` 和 `rollback` 保持同一个状态目录。例如：

```bash
sudo python3 migrate.py inspect --legacy /srv/jianmen-old --target /srv/glowlink
sudo python3 migrate.py migrate --legacy /srv/jianmen-old --target /srv/glowlink \
  --state-dir /srv/jianmen-migration-state --preview-host 192.168.1.199
sudo python3 migrate.py rollback --legacy /srv/jianmen-old --target /srv/glowlink \
  --state-dir /srv/jianmen-migration-state
```

## 6. 状态目录怎么看

| 路径 | 内容 |
| --- | --- |
| `state.json`、`lock` | 本次进度、部署路径、旧服务状态和并发锁。用 `phase` 查看是否已回滚或验收 |
| `backup/` | 旧 剑门 和若依 MySQL 的冷备及旧配置。完成标记为 `backup/complete.json` |
| `jm-*/` | 一次候选尝试。包含源数据副本、数据库导出、升级报告、`accounts.csv` 以及验收结果。切换前候选数据位于其 `data/` 下 |
| `target-activation.json`、`target.env.before` | 初始化新版的授权记录，以及切换前的新版环境配置 |
| `rolled-back-data-*/` | 回滚时移出的已迁移新版数据。正式部署目录的 `data/` 恢复为切换前的初始化数据 |
| `rollback-dataset-files-*.json` | 旧版知识库文件引用修复的变更对照 |

回滚后的再次演练使用新的状态目录。沿用默认部署路径时，可以执行下列命令。后续重试或回滚均用相同的 `--state-dir`。

```bash
sudo python3 migrate.py migrate --state-dir /opt/jianmen-migration-state-rehearsal \
  --preview-host 192.168.1.199 --preview-port 18080
```
