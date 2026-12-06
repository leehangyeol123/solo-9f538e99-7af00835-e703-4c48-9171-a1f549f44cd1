# 共享构建缓存(CI 前端资源包)

Flask + SQLite 的共享构建缓存:工作器按缓存键领回执、凭回执交 ZIP 包,
服务端计算 SHA-256;同轮出现不同摘要即隔离该键,维护者可开一轮复验,
两台不同工作器交出相同摘要后才恢复下载。

## 启动

```bash
docker compose up --build        # 监听 8000 端口,数据存 named volume
# 本地直跑:pip install -r app/requirements.txt && python3 app/app.py
```

环境变量:`MAINTAINER_TOKEN`(复验接口令牌,默认 `dev-token`)、
`DB_PATH`(默认 `/data/cache.db`)、`PORT`(默认 `8000`)。

## 实现

**数据模型(SQLite,WAL)**
- `keys`:cache_key、轮次 round、状态(`empty`/`available`/`quarantined`/`reverifying`)、已确认摘要。
- `receipts`:一次性回执 token,绑定 (cache_key, worker_id, round);上传时校验未消费且轮次匹配。
- `bundles`:资源包 BLOB + 摘要 + 工作器 + 轮次。

**状态机(每个缓存键)**
- 第 1 轮(常规):首包确认摘要即可下载;同轮再收到不同摘要 → `quarantined`,下载与查询命中立即停止。
- 复验轮(≥2):维护者 `POST /api/keys/<key>/reverify`(需令牌)开新轮,旧回执因轮次不匹配全部失效;
  同一摘要集齐 **2 台不同工作器**(`COUNT(DISTINCT worker_id)`)才恢复 `available`;
  恢复后同轮再遇不同摘要会再次隔离,可再开一轮复验。
- 上传全程在 `BEGIN IMMEDIATE` 事务内完成,回执校验、落包、状态迁移原子提交。

**接口**
| 方法/路径 | 说明 |
|---|---|
| `POST /api/receipts` | `{cache_key, worker_id}` → 回执 token 与所属轮次 |
| `POST /api/upload` | multipart:`receipt` + `bundle`(ZIP)→ 服务端算 SHA-256 |
| `GET /api/keys/<key>` | 查询;`?wait=N`(≤30s)在复验期间限时等待,否则立即返回未命中 |
| `GET /api/keys` | 全部键状态 + 最近上传(供页面轮询) |
| `GET /download/<key>` | 仅 `available` 可下,否则 409 + 未命中原因 |
| `POST /api/keys/<key>/preview` | 命中键开浏览器预览:`{entry}` 为 ZIP 内 HTML 入口 |
| `GET /preview/<token>/<zip 内路径>` | 预览页面与资源,仅从绑定包读取;失效返回 410 |
| `POST /api/keys/<key>/reverify` | 维护者开复验(头 `X-Maintainer-Token` 或表单 `token`) |

**浏览器预览(第 6 组需求)**

- 在原页点表格里的命中键 → 自动填入缓存键,填 ZIP 内 HTML 入口(如 `dist/index.html`),
  点「打开预览」得到 `POST /api/keys/<key>/preview` 返回的链接。原页另有状态表
  (3s 自动刷新)与领回执、交包、查询(可设等待秒数)、开复验表单。
- 预览 token 记录 `(cache_key, round, digest, entry)`,链接路径直接映射 ZIP 内相对路径:
  `/preview/<token>/dist/index.html`、`/preview/<token>/dist/css/site.css`、
  `/preview/<token>/dist/img/logo.png`。因此包内 `css/site.css`、`img/logo.png`
  等相对引用照常解析,且页面、样式、图片都由**同一份 ZIP** 读取。
- 每次页面/资源请求都重新核对 token 与键的实时状态:键被隔离、进入新轮次、
  或第 2 轮恢复到与旧链接相同的摘要,旧链接一律 410(页面和资源分别校验)。
  新轮即使摘要回到原值也必须重新 `POST .../preview` 拿新 token。
- 响应头 `Cache-Control: no-store`;沙箱 CSP:`sandbox allow-same-origin`(无
  `allow-scripts`)+ `script-src 'none'`、`connect-src 'none'`、`frame-ancestors 'none'`,
  样式/图片/字体只允许本预览路径。浏览器实测包内 `<script>` 不执行、页面内注入脚本被拦。
- ZIP 校验:路径归一化后重复(含 `./a` 与 `a`、`a` 与 `a/../a` 等)→ 409 拒绝开预览;
  入口必须是包内 HTML 否则 400/404;越界路径 → 400/404;缺失资源 → 404;解压总量上限 512 MiB。
- 预览 token 有效期 6 小时(`PREVIEW_TTL_SECONDS`),过期同样视为失效。

未命中原因:`no_artifact`(从未有包)、`quarantined`(同轮摘要冲突)、`reverifying`(复验进行中)。

## 实测

`python3 scripts/selftest.py`(仅用标准库,自动起临时服务)—— **44 项检查全部通过**,覆盖:
- 新键首包即可下载,内容 SHA-256 一致;
- 同轮不同摘要 → 隔离,下载 409,查询返回 `quarantined`;
- 错误令牌开复验被拒(403);复验后旧回执交包被拒(409 stale);
- 复验期间查询立即返回 `reverifying`;`wait=2` 约 2s 后仍返回未命中;
- 复验首包不恢复、同一工作器重复摘要不计数;第二台工作器相同摘要 → 恢复;
- 恢复瞬间 `wait=10` 的挂起查询被及时唤醒并返回命中;
- 恢复后同轮再现不同摘要 → 再次隔离,第二轮复验以新摘要恢复;
- 回执一次性(重复使用 409)、未知键 `no_artifact`。

`python3 scripts/previewtest.py` —— **58 项检查全部通过**,覆盖:
- 命中键开预览,链接绑定轮次与摘要;入口缺失 404、非 HTML 400、越界 400、未命中 409;
- 页面、相对路径 CSS、相对路径图片均从同一 ZIP 返回,类型正确、`no-store`;
- 缺失样式/图片/越界资源 404;ZIP 内归一化重名路径拒绝开预览(409);
- 隔离后旧页面与旧资源链接均 410,且不能再开预览;
- 换轮(未恢复)→ 旧链接 410;第 2 轮恢复**原摘要**后旧链接仍 410,必须重新开预览。

`python3 scripts/browsertest.py`(Playwright + Chromium,需先安装浏览器)—— **15 项检查通过**:
- 真实浏览器中从原页选中命中键、填入口、打开预览;
- 本包样式生效(`rgb(12, 34, 56)`)、本包 PNG 加载且 URL 属于预览路径;
- 包内 `<script>` 未执行、页面内注入脚本被沙箱/CSP 拦下、`connect-src 'none'` 拦截页面内 fetch;
- 缺失资源浏览器请求 404;隔离后浏览器打开旧页面显示拒绝、旧资源 410。

## 待补项

- 本环境无 Docker(`docker` 命令与 daemon 均不可用,rootless `unshare` 也被禁止),
  `docker compose up` 未实机跑过;Dockerfile/compose 仅做静态检查。预览功能走的是
  Flask 路由,不依赖 Docker,已用本地 Flask + 临时 SQLite 实测。建议在有 Docker 的机器上
  验证一次构建与卷持久化。
- 生产化:换 gunicorn、回执/上传/预览加认证与限流、维护者令牌改密管;包体可改存对象存储(SQLite 仅存元数据)。
- 每次预览请求都会解压整份 ZIP,大包下开销高;可用带缓存的解压索引或对象存储直读。
- 预览沙箱仍保留 `allow-same-origin`(相对资源加载所需);脚本已被禁用且 `connect-src 'none'`,
  但仍有同源 GET 请求面。若需更强隔离,可把预览放到独立源/独立路径域。
- 复验轮内不同摘要并存时目前静默等待多数一致,没有冲突告警与界面明细;等待唤醒为 0.2s 轮询,可换条件变量/通知。
- 无包体大小分片、断点续传与保留策略(旧轮次包体清理)。
