# Płatnerz (working name)

A self-hosted service that watches your applications, finds out why things fail, proposes fixes for you to approve, and checks after the release whether they helped.

**Status: design stage. There is no code yet.**

## How it will work

1. Every application has a small adapter that exports daily error counts in one fixed format, without personal data.
2. Plain code groups the errors into problems and ranks them.
3. A model with read-only access to the source code looks for the cause and writes a card: evidence, cause, proposed fix, risk, expected result.
4. You approve or reject the card in a web panel. Nothing is changed without you.
5. An approved card becomes a work order for the coding tool of your choice.
6. After the release the service compares the numbers before and after.

## Rules of this repository

- It is meant to become public. Commit no secrets, no real data and no names of private applications or clients, because git history keeps deleted files too.
- Examples and tests use an invented demo application.
- No licence has been chosen yet. Until there is a `LICENSE` file, all rights are reserved.
