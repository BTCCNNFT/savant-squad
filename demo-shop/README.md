# demo-shop

A tiny store API (Flask-style, no real server needed) used to demo
`savant-squad`. Auth, sessions, checkout, pricing, orders and inventory
live in separate files on purpose: the interesting issues are the ones
that only appear when two files are read together.

Run the squad on it:

```bash
export SUBQ_API_KEY="sk-..."
python3 ../squad.py analyze . --out ../demo-report
```

No database, no install step — the code is plain Python meant to be read,
not executed. (Flask imports are present for realism; the review does not
need to run the app.)
