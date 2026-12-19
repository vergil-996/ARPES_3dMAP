"""Run BandScope from a source checkout."""
import sys

if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--selftest-child":
        # 冻结版或源码自测子进程入口：直接进入自测子进程调度，不预先创建主窗口。
        from bandscope.kernel._selftest_child import main as selftest_child_main

        raise SystemExit(selftest_child_main([sys.argv[2]]))
    if len(sys.argv) == 3 and sys.argv[1] == "--agent-mcp":
        # 外部 MCP 客户端的 stdio 适配进程：直接进入 2.0 Agent 桥接，不创建 QApplication。
        from bandscope.builtin.agent.mcp_bridge import main as mcp_main

        raise SystemExit(mcp_main(sys.argv[2]))
    from bandscope.kernel.bootstrap import main

    raise SystemExit(main())
