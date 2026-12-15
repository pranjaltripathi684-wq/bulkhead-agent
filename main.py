"""
Run Bulkhead-agent from the project folder without installing it:

    python main.py "How much free disk space do I have?"     # same as: bulkhead-agent run "..."
    python main.py chat | tui | dashboard | audit verify | ...

After `pip install -e .` the same commands are available as `bulkhead-agent ...`.
"""

from bulkhead_agent.cli import main

if __name__ == "__main__":
    main()
