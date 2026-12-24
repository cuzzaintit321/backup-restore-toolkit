# Contributing

For backup-restore-toolkit, discuss proposed changes with the maintainer before submitting a pull request. Keep changes focused, document behavior, run relevant tests and never include credentials or third-party material without permission.

## Local Verification

Before submitting changes, run:

```bash
ruff check .
bandit -r backup.py tests
python3 -m compileall -q backup.py tests
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

## Licensing

See [LICENSE](LICENSE). Contributions must be your own or properly authorized. Agree on contribution licensing in writing before submitting proprietary code; no transfer of ownership is implied. Commercial licensing inquiries: [jasonpauledwards.com](https://jasonpauledwards.com/).
