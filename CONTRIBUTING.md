# Contributing
StatTrack is an academic prototype. Contributions should stay focused on the documented local-first scope and should not introduce public hosting, account sharing, or external write actions without an explicit design and security review.


## Before making a change

1. Check the current scope in [README.md](README.md) and planned work in [ROADMAP.md](ROADMAP.md).
2. For a substantial change, open an issue first so the intended behavior and acceptance criteria are clear.
3. Keep changes small, document user-visible behavior, and add focused tests for new behavior.

## Development setup

Python 3.10 or newer is required. The application and test suite use only the standard library.

```powershell
python -m unittest discover -s tests -v
```

Do not use real credentials in tests. Provider HTTP interactions should be mocked. Use synthetic records for examples and fixtures.

## Pull request checklist

- [ ] The change is limited to the agreed scope.
- [ ] Relevant tests pass locally.
- [ ] User-facing documentation is updated.
- [ ] No `.env`, database, token, personal data, or other secret is included.
- [ ] Any provider behavior that was not tested with an approved live app is identified as unverified.

## License status

No license has been selected. This repository does not grant permission to reuse or redistribute its contents. Confirm applicable rights before sharing contributions.