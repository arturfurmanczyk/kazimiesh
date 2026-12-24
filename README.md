# Płatnerz (working name)

A self-hosted service that watches your applications, finds out why things fail, proposes fixes for you to approve, and checks after the release whether they helped.

**Status: early development.** The shared core exists: export format, settings, types, database and an invented demo shop. There is nothing to run yet.

## How it will work

1. Every application has a small adapter that exports daily error counts in one fixed format, without personal data.
2. Plain code groups the errors into problems and ranks them.
3. A model with read-only access to the source code looks for the cause and writes a card: evidence, cause, proposed fix, risk, expected result.
4. You approve or reject the card in a web panel.
5. An approved card becomes a work order for the coding tool of your choice.
6. After the release the service compares the numbers before and after.

## Later: the full loop

Planned, not available yet. The service will also write the fix on its own branch, test it, let a second model review it, release it and undo it when the application stops working. You choose the level for every application:

1. you approve the card and then the finished change;
2. you approve only the finished change;
3. small, low-risk changes go in by themselves, and you can undo them.

Payments, prices, permissions, secrets and database migrations always wait for you. The model never holds the keys to production.

## Tests

You need Python and Docker. The tests run without network:

```
python scripts/test.py -q
```

## Rules of this repository

- It is meant to become public. Commit no secrets, no real data and no names of private applications or clients, because git history keeps deleted files too.
- Examples and tests use an invented demo application.
- No licence has been chosen yet. Until there is a `LICENSE` file, all rights are reserved.
