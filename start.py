"""Run BandScope from a source checkout."""
import sys

if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--agent-mcp":
        from bandscope.app.mcp_bridge import main as mcp_main
        raise SystemExit(mcp_main(sys.argv[2]))
    from bandscope.app.startup import main
    raise SystemExit(main())
