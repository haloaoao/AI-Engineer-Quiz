# 素材检索与结果导出

[开发分支 feature/asset-search](https://github.com/haloaoao/AI-Engineer-Quiz/tree/feature/asset-search) 从上游 `3aa137c` 创建。完整提交历史保留在 Fork 中。

## 启动与验证

需要 Python 3.10+ 和支持 FTS5 的 SQLite。以下命令在项目根目录执行，适用于 macOS / Linux。使用全新的数据目录，演示数据只需生成一次。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
export KEEPSTACK_AI_ENABLED=false KEEPSTACK_OCR_ENABLED=false
export KEEPSTACK_HOST=127.0.0.1
python -m pytest -q -rs
python -m keepstack seed
python -m keepstack
```

打开 <http://127.0.0.1:8000>，用演示账号 `admin` / `admin` 登录。

1. 初始有 24 条素材、3 个集合。每页 12 条，进入第二页点击 **Export all CSV**，应下载 24 条素材和一行表头。改选 **Oldest** 后回到第一页。
2. 选择 **Environment & Survey**、类型 **image**，搜索 `coast`，依次包含 `coast`、`survey`，排除 `terrain`，应匹配 2 条。再排除 `coast` 应为 0 条，此时导出只有表头。点击标签可移除条件，**Clear filters** 清空筛选。
3. 打开一条素材，修改标题、描述并保存，输入新标签后按回车。用新词搜索并导出，核对字段。删除标签后再按该标签检索，确认结果更新。

## 实测结果

- macOS、Python 3.12.16 下运行全套测试及逆序测试（先 test_library 再 test_core），两次均为 31 项通过，2 项跳过，0 项失败。跳过的是缺少本地视觉模型和 Tesseract 的原项目测试。另有 3 条框架弃用警告。
- 单独执行 `python -m pytest -q tests/test_library.py` 可复现题目中的 harbor 场景，9 项均通过。每个用例使用临时 SQLite 库，自动生成 13 条素材，包含 5 条匹配记录、同时间记录及各类反例。通过登录后的 HTTP 请求验证正反序跨页 UUID、全部包含与任一排除、编辑后索引、鉴权和 CSV 内容。另生成 205 条多行中文记录验证导出超过单页上限和分块边界。回归测试还覆盖 BOM 字节、中文检索、URL 编码标签删除及导出暂停期间的并发写入。
- 本机 Chrome 验证了上述页面操作，并通过延迟旧请求、模拟 HTTP 500 验证快速切换、加载失败重试和下载失败提示。另验证了 401 返回登录页、重复选择标签保持选中及第二页编辑后保留页码。浏览器验证未纳入 CI。

## 实现与限制

- 列表和导出共用 FastAPI 筛选参数及 SQL 条件。仅查询 active 素材，沿用 FTS5 前缀搜索。空白关键词不限，纯标点返回空集。重复传入 `include_tag` 或 `exclude_tag` 指定多个标签，兼容原 `tag` 参数。按完整名称小写去重，利用关联表唯一约束计数，排除条件使用 NOT EXISTS。侧栏数字为全库 active 统计。
- 创建时间相同时按同方向的素材 ID 排序。列表使用 LIMIT/OFFSET，非法分页参数返回 422。前端在输入时立即使旧请求失效。修复原页面 JSON 请求缺少默认 POST 导致的登录和新增标签失败。
- `GET /api/assets/export.csv` 沿用 Bearer 鉴权，忽略分页。每个导出使用独立只读连接，返回响应前执行查询，流结束时在 finally 中关闭游标和连接。服务端按素材合并标签并分块输出带 BOM 的 UTF-8 CSV，标签列是按名称排序的 JSON 字符串数组，无标签为 `[]`。保留原始文本，处理不可信素材时建议用表格软件按文本导入，避免公式求值。
- 未发现未完成的必做项。页面采用关键词检索，未接入语义检索。数据变更时不保证跨请求快照。深分页有偏移扫描成本，浏览器下载前需缓存完整 Blob，未做大规模压力测试。无新增运行时依赖。
