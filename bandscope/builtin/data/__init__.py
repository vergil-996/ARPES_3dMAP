"""bandscope.builtin.data：数据源与计算调度随附插件（``builtin.data``）。

提供 ``core.data``（``IDataService``）与 ``core.compute``（``IComputeService``）。
包初始化保持轻量：导入期不创建线程、不读磁盘、不初始化任何服务。
"""
