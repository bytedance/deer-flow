'use strict';

// Read-only routing proposal. No GitHub mutation is implemented in this pilot.
const { createHash } = require('node:crypto');

function fingerprint(files) {
  const paths = files.map(f => JSON.stringify([f.filename, f.previous_filename || ''])).sort();
  return createHash('sha256').update(JSON.stringify(paths)).digest('hex');
}

function logins(values) {
  if (!Array.isArray(values) || values.some(v => typeof v !== 'string' || !/^[a-z0-9](?:[a-z0-9-]{0,38})$/i.test(v))) {
    throw new Error('Expected GitHub user logins');
  }
  return [...new Set(values.map(v => v.toLowerCase()))];
}

function validate(config) {
  if (![1, 2].includes(config.max_reviewers) || !Array.isArray(config.routes)) {
    throw new Error('Expected routes and max_reviewers of 1 or 2');
  }
  const paused = new Set(logins(config.paused));
  const names = new Set();
  const routes = config.routes.map(route => {
    if (typeof route.name !== 'string' || !/^[a-z][a-z0-9-]*$/.test(route.name) || names.has(route.name)) {
      throw new Error('Invalid or duplicate route name');
    }
    names.add(route.name);
    const hasArea = typeof route.area === 'string' && /^area:[a-z][a-z0-9-]*$/.test(route.area);
    const hasPrefixes = Array.isArray(route.prefixes) && route.prefixes.length > 0 &&
      route.prefixes.every(p => typeof p === 'string' && p.endsWith('/') &&
        !p.startsWith('/') && !p.includes('..') && !/[*?\\]/.test(p));
    if ((hasArea && route.prefixes === undefined) === (hasPrefixes && route.area === undefined)) {
      throw new Error('Each route needs exactly one area or a list of directory prefixes');
    }
    return { ...route, reviewers: logins(route.reviewers).filter(login => !paused.has(login)) };
  });
  return { max: config.max_reviewers, routes };
}

function plan({ config, pr, files, areas, excluded = [] }) {
  const { max, routes } = validate(config);
  if (pr.draft || pr.state !== 'open') return { skipped: true, reason: 'draft-or-closed' };
  if (!Number.isSafeInteger(pr.number) || pr.number <= 0 ||
      !Number.isSafeInteger(pr.changed_files) || files.length !== pr.changed_files ||
      files.some(f => typeof f.filename !== 'string' ||
        (f.previous_filename !== undefined && typeof f.previous_filename !== 'string'))) {
    throw new Error('Incomplete or invalid changed-file list');
  }
  const ignore = new Set([...excluded, pr.user.login].filter(v => typeof v === "string").map(v => v.toLowerCase()));
  const paths = files.flatMap(f => [f.filename, f.previous_filename].filter(Boolean));
  const matched = routes.filter(route => route.area ? areas.includes(route.area) :
    route.prefixes.some(prefix => paths.some(path => path.startsWith(prefix))));
  const selected = [];
  const assignments = [];
  for (const route of matched) {
    const eligible = route.reviewers.filter(login => !ignore.has(login));
    // Stable per-PR rotation: repeated runs of one PR do not reshuffle.
    const existing = selected.find(login => eligible.includes(login));
    const reviewer = existing || (selected.length < max && eligible.length ?
      eligible[pr.number % eligible.length] : null);
    if (reviewer && !selected.includes(reviewer)) selected.push(reviewer);
    assignments.push({ route: route.name, reviewer, eligible: eligible.length });
  }
  return {
    skipped: false,
    matched: matched.map(route => route.name),
    reviewers: selected,
    uncovered: assignments.filter(a => !a.reviewer).map(a => a.route),
    assignments,
  };
}

async function dryRun({ github, context, core, config, routingContext }) {
  const { owner, repo } = context.repo;
  const number = context.payload.pull_request.number;
  const params = { owner, repo, pull_number: number, per_page: 100 };
  const get = async () => (await github.rest.pulls.get({ owner, repo, pull_number: number })).data;
  const current = await get();
  const isCurrent = p => p.state === 'open' && !p.draft &&
    p.head.sha === routingContext.head && p.base.sha === routingContext.base;
  const skip = reason => {
    const result = { skipped: true, reason };
    core.info(JSON.stringify({ mode: 'dry-run', pr: number, ...result }));
    return result;
  };
  if (!isCurrent(current)) return skip('stale-head-base-or-draft');
  const files = await github.paginate(github.rest.pulls.listFiles, params);
  if (files.length !== current.changed_files || fingerprint(files) !== routingContext.fingerprint) {
    return skip('incomplete-or-changed-files');
  }
  const reviews = await github.paginate(github.rest.pulls.listReviews, params);
  const history = await github.paginate(github.rest.issues.listEventsForTimeline, {
    owner, repo, issue_number: number, per_page: 100,
  });
  const latest = await get();
  if (!isCurrent(latest)) return skip('stale-head-base-or-draft');
  // Conservatively exclude anyone previously requested (including manually
  // removed requests), currently requested, or already reviewed at any head.
  const excluded = [
    ...latest.requested_reviewers.map(u => u.login),
    ...reviews.filter(r => r.user && r.state !== 'PENDING').map(r => r.user.login),
    ...history.filter(e => ['review_requested', 'review_request_removed'].includes(e.event) &&
      e.requested_reviewer).map(e => e.requested_reviewer.login),
  ];
  const result = plan({ config, pr: latest, files, areas: routingContext.areas, excluded });
  core.info(JSON.stringify({ mode: 'dry-run', pr: number, head: latest.head.sha, ...result }));
  return result;
}

module.exports = { plan, fingerprint, dryRun };
