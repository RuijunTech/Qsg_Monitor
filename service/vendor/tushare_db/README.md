# vendored tushare_db

从 https://github.com/huajun1983/tushare_db 提取（commit 7bdeb12）。

仅保留了服务运行时需要的核心：config / database / models / query_service / downloaders / docs/api_specs.json。
- 顶层模块导入（config/database/models/downloaders），由 datasources/tushare.py 通过 sys.path 注入后导入。
- 未包含：main.py（CLI）、common.py（依赖 tushare SDK，仅 fetch_tdx_concepts 脚本使用）、alembic/、state/、tests/、data/。
- 上游变更需手动同步到本目录。
