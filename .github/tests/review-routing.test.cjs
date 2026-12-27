const { test } = require('node:test');
const assert = require('node:assert/strict');
const { plan, fingerprint, dryRun } = require('../../scripts/review_routing.cjs');

const config = {
  max_reviewers: 2,
  paused: ['paused'],
  routes: [
    { name: 'memory', prefixes: ['backend/memory/'], reviewers: ['paused', 'alice', 'bob'] },
    { name: 'backend', area: 'area:backend', reviewers: ['ALICE', 'carol'] },
    { name: 'docs', area: 'area:docs', reviewers: ['dave'] },
  ],
};
const files = [
  { filename: 'backend/new.py', previous_filename: 'backend/memory/old.py' },
  { filename: 'docs/readme.md' },
];
const areas = ['area:backend', 'area:docs'];
const pr = { number: 2, state: 'open', draft: false, user: { login: 'alice' }, head: { sha: 'a' }, base: { sha: 'b' }, changed_files: 2 };
const input = { config, pr, files, areas, excluded: [] };

test('one candidate per matched route, two per PR, rename old path, paused and author excluded', () => {
  const p = plan(input);
  assert.deepEqual(p.matched, ['memory', 'backend', 'docs']);
  assert.deepEqual(p.reviewers, ['bob', 'carol']);
  assert.deepEqual(p.uncovered, ['docs']);
});
test('existing, previous and removed requests and review history exclude the login case-insensitively', () => {
  const p = plan({ ...input, excluded: ['BOB', 'carol'] });
  assert.deepEqual(p.reviewers, ['dave']);
  assert.deepEqual(p.uncovered, ['memory', 'backend']);
});
test('rotation is deterministic and varies by PR number; overlapping selection is deduplicated', () => {
  const c = { max_reviewers: 2, paused: [], routes: [
    { name: 'a', area: 'area:backend', reviewers: ['alice', 'bob'] },
    { name: 'b', area: 'area:docs', reviewers: ['alice', 'bob'] },
  ] };
  const p = { ...pr, user: { login: 'other' } };
  assert.deepEqual(plan({ ...input, config: c, pr: p }).reviewers, ['alice']);
  assert.deepEqual(plan({ ...input, config: c, pr: { ...p, number: 3 } }).reviewers, ['bob']);
});
test('draft and closed PRs are skipped, no volunteer leaves a route uncovered', () => {
  for (const p of [{ ...pr, draft: true }, { ...pr, state: 'closed' }]) assert.equal(plan({ ...input, pr: p }).skipped, true);
  assert.deepEqual(plan({ ...input, config: { ...config, routes: [{ name: 'empty', area: 'area:docs', reviewers: [] }] } }).uncovered, ['empty']);
});
test('malformed configuration and incomplete file list fail closed', () => {
  for (const max_reviewers of [0, 3, '2']) assert.throws(() => plan({ ...input, config: { ...config, max_reviewers } }));
  assert.throws(() => plan({ ...input, files: files.slice(1) }));
  assert.throws(() => plan({ ...input, config: { ...config, routes: [{ name: 'x', area: 'area:docs', prefixes: ['docs/'], reviewers: [] }] } }));
});
test('fingerprint binds both rename paths and does not depend on file ordering', () => {
  assert.equal(fingerprint(files), fingerprint([...files].reverse()));
  assert.notEqual(fingerprint(files), fingerprint([{ filename: 'backend/new.py' }, files[1]]));
});
test('live dry-run excludes prior requests and reviewers, rejects changed head, and uses GET only', async () => {
  const p = { ...pr, requested_reviewers: [{ login: 'BOB' }] };
  const calls = [];
  const github = {
    paginate: async (fn) => fn(),
    rest: {
      pulls: {
        get: async () => ({ data: p }),
        listFiles: async () => files,
        listReviews: async () => [{ user: { login: 'carol' } }],
      },
      issues: { listEventsForTimeline: async () => [{ event: 'review_request_removed', requested_reviewer: { login: 'dave' } }] },
    },
  };
  const context = { repo: { owner: 'base', repo: 'repo' }, payload: { pull_request: { number: 2 } } };
  const ctx = { head: 'a', base: 'b', fingerprint: fingerprint(files), areas };
  const core = { info: (msg) => calls.push(msg) };
  const result = await dryRun({ github, context, core, config, routingContext: ctx });
  assert.deepEqual(result.reviewers, []);
  assert.equal(calls.length, 1);
  assert.equal((await dryRun({ github, context, core, config, routingContext: { ...ctx, head: 'old' } })).skipped, true);
});
test('bot authors and bot reviews do not invalidate human volunteer routing', () => {
  const p = plan({ ...input, pr: { ...pr, user: { login: 'dependabot[bot]' } }, excluded: ['copilot[bot]'] });
  assert.equal(p.skipped, false);
  assert.ok(p.reviewers.length > 0);
});
