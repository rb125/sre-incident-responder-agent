# Expected Root Cause Analysis: Database Query Timeout Incident

## Root Cause

An unindexed `SELECT * FROM users` query was introduced in commit `abc123def456` ("Add user activity tracking") and deployed at approximately 14:15 UTC. The query performs a full sequential scan on the `users` table, which contains approximately 2 million rows. Without a supporting index on the `last_active` column, each execution of this query forces the database to scan all 2M+ rows, consuming excessive I/O and saturating the database connection pool.

The affected code path is located at `src/services/UserService.js:47` in the `getActiveUsers()` method. The previous implementation used a cache layer (`this.cache.get('active_users')`), which was removed and replaced with a direct, unoptimized database query.

## Timeline

| Time (UTC)       | Event                                                              |
|------------------|--------------------------------------------------------------------|
| 13:30            | Commit `ghi789jkl012` deployed - README typo fix (no impact)      |
| 13:45            | Commit `def456ghi789` deployed - dependency updates (no impact)    |
| 14:15            | Commit `abc123def456` deployed - user activity tracking feature    |
| ~14:22           | Database connection pool utilization reaches 97%                   |
| ~14:23           | Database query duration alert fires (avg 4800ms)                   |
| 14:23:40         | First query timeout errors appear in application logs              |
| 14:23:41         | Connection pool fully exhausted (50/50 connections)                |
| 14:23:44         | Circuit breaker opens for database connections                     |
| 14:23:45         | Critical alert fires: p95 latency at 5234ms, error rate at 45%    |

## Evidence

1. **Direct code correlation**: Commit `abc123def456` replaced a cached lookup with a direct `SELECT * FROM users WHERE last_active > NOW() - INTERVAL '24 hours' ORDER BY last_active DESC` query. The `users` table has no index on the `last_active` column, as confirmed by the database logs showing "Index used: NONE (sequential scan)" with 2,147,483 rows examined.

2. **Temporal correlation**: The deployment of commit `abc123def456` at 14:15 directly precedes the onset of errors at 14:23:40. The ~8 minute gap is consistent with gradual connection pool exhaustion as concurrent requests accumulate slow queries.

3. **Stack trace confirmation**: All error stack traces originate from `UserService.getActiveUsers` at `src/services/UserService.js:47`, which is exactly the code path modified in the suspect commit.

4. **Database-level evidence**: PostgreSQL slow query logs confirm the problematic query is performing a sequential scan on a 2M-row table, taking ~4892ms per execution, with high disk I/O (847,291 buffer reads from disk, 78.3% I/O wait).

## Impact

- **Latency**: p95 response time increased from 198ms to 5,234ms (approximately 25x increase). p99 latency reached 12,450ms.
- **Error rate**: Increased from 0.3% baseline to 45.0%, affecting nearly half of all incoming requests.
- **Throughput**: Request throughput dropped from 1,250 rps to 870 rps as clients timed out and backed off.
- **Blast radius**: Connection pool exhaustion caused cascading failures across multiple endpoints (`/api/users/active`, `/api/users/:id`, `/api/users/:id/track`, `/api/dashboard`), not just the endpoint using the new query.
- **User impact**: 892 failed requests in the 60 seconds preceding the alert. Users experienced timeouts and 503 errors across all user-related API endpoints.

## Proposed Fix

### Immediate Mitigation (choose one)

**Option A - Revert the commit (recommended for fastest recovery):**
```bash
git revert abc123def456
```
This restores the cached lookup in `getActiveUsers()` and immediately eliminates the problematic query.

**Option B - Add database index:**
```sql
CREATE INDEX CONCURRENTLY idx_users_last_active ON users (last_active DESC);
```
Note: `CREATE INDEX CONCURRENTLY` on a 2M-row table may take several minutes. This is suitable only if the revert is not feasible.

### Follow-up Actions

1. Add the missing index on `users.last_active` before re-deploying the activity tracking feature.
2. Add an index on `user_activity_log.user_id` and `user_activity_log.timestamp` (noted as a TODO in the commit).
3. Refactor `getActiveUsers()` to avoid `SELECT *` -- select only the required columns.
4. Reintroduce caching for the active users list to reduce database load.
5. Add query execution time monitoring and alerting to catch slow queries before they saturate connection pools.
6. Consider adding a code review checklist item for database query performance review, including `EXPLAIN ANALYZE` output for new queries against large tables.

## Confidence

**95%** - The evidence strongly supports this conclusion. The temporal correlation between the deployment and the onset of errors, the direct code change introducing an unindexed full-table scan, the stack traces pointing to the exact modified code path, and the database-level confirmation of sequential scans all converge on the same root cause. The only minor uncertainty is whether additional contributing factors (e.g., concurrent load spike) accelerated the onset of symptoms.
