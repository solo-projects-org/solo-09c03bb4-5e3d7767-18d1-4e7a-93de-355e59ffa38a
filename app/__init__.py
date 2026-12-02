"""港区环保组风向分布报送与供数服务。

模块划分：
- domain:  风向分箱、UTC 时间/月份等纯函数规则
- db:      SQLite 连接、schema 与写串行锁
- schemas: Pydantic 请求模型（严格整数校验）
- errors:  业务异常
- services: 报送去重、聚合维护、更正批次两阶段事务
- main:    FastAPI 路由
"""

__version__ = "1.0.0"
