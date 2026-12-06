# 1. SQLite with WAL, not a database server

**Status:** accepted

## Context

The pipeline has one writer at a time (the job lock) plus intake requests, a catalogue of
thousands of products, and readings in the tens of thousands a day. It runs on a single small
server next to other services.

## Decision

SQLite in WAL mode: readers never block the writer and the writer never blocks readers. Every
write takes the lock at the start (`BEGIN IMMEDIATE`) and waits on `busy_timeout`, so an
intake request and a job queue instead of failing halfway. Backups use SQLite's online backup
API.

## Consequences

- No server to run, patch or monitor; a backup is one file; tests run against the real engine
  in memory.
- One machine only, and writes are serialised. If intake grew to many concurrent writers, or
  the API needed several hosts, the move would be to PostgreSQL. All data SQL lives in
  `storage/repository.py` (migrations and the run history are the only other SQL) and uses
  portable features, so that move is contained.
