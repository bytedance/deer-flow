#!/usr/bin/env python3
"""Replay trusted triage routing over JSON PR metadata, without GitHub access.

Input: a list of {number, author, changed_files, files} rows, where files use
GitHub listFiles fields filename and optional previous_filename. Incomplete
rows are counted, not silently treated as uncovered. --simulate uses fictional
reviewers solely to estimate distribution before volunteers opt in.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from check_label_declarations import TRIAGE_WORKFLOW, workflow_scripts

ROOT = Path(__file__).resolve().parent.parent

NODE = r"""
const fs = require('node:fs');
const { plan } = require('./scripts/review_routing.cjs');
const { script, samples, config, simulate } = JSON.parse(fs.readFileSync(0, 'utf8'));
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const triage = new AsyncFunction('github', 'context', 'core', script);
const simulated = { ...config, paused: [], routes: config.routes.map((r,i) => ({
  ...r, reviewers: ['pilot-' + (i % 3 + 1), 'pilot-' + ((i + 1) % 3 + 1)],
})) };
const report = { sampled: samples.length, complete: 0, incomplete: [], broad_overlap: {}, route_overlap: {}, no_match_prs: [], route_matches: {},
  actual: { requests: 0, uncovered_prs: 0, prs_with_unassigned_routes: 0, reviewer_load: {} },
  simulated: simulate ? { requests: 0, uncovered_prs: 0, prs_with_unassigned_routes: 0, reviewer_load: {} } : null };
function tally(obj, count) { obj[count] = (obj[count] || 0) + 1; }
function aggregate(stats, p) {
  stats.requests += p.reviewers.length;
  if (!p.reviewers.length) stats.uncovered_prs++;
  if (p.uncovered.length) stats.prs_with_unassigned_routes++;
  p.reviewers.forEach(reviewer => tally(stats.reviewer_load, reviewer));
}
async function main() {
  for (const sample of samples) {
    if (!Array.isArray(sample.files) || sample.files.length !== sample.changed_files) {
      report.incomplete.push(sample.number); continue;
    }
    const pr = { number: sample.number, state: 'open', draft: false, changed_files: sample.changed_files,
      user: {login: sample.author}, head: {sha: 'replay'}, base: {sha: 'replay'} };
    let routing;
    // Only trusted checkout workflow code is evaluated, against a metadata-only stub.
    const github = { paginate: (fn) => fn(), rest: {
      pulls: { listFiles: () => sample.files },
      issues: { listLabelsOnIssue: () => [], addLabels: () => {}, removeLabel: () => {} },
    } };
    await triage(github, {repo:{owner:'offline',repo:'offline'},payload:{pull_request:pr,action:'synchronize'}},
      {info(){},setOutput(name,value){if(name === 'routing_context') routing = JSON.parse(value);}});
    if (!routing) throw new Error('Missing routing_context output');
    const input = {pr, files: sample.files, areas: routing.areas, excluded: []};
    const actual = plan({ ...input, config });
    report.complete++;
    tally(report.broad_overlap, routing.areas.length);
    tally(report.route_overlap, actual.matched.length);
    if (!actual.matched.length) report.no_match_prs.push(sample.number);
    actual.matched.forEach(route => tally(report.route_matches, route));
    aggregate(report.actual, actual);
    if (simulate) aggregate(report.simulated, plan({...input,config:simulated}));
  }
  console.log(JSON.stringify(report, null, 2));
}
main().catch(error => { console.error(error); process.exitCode = 1; });
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample", type=Path)
    parser.add_argument("--simulate", action="store_true")
    args = parser.parse_args()
    (script,) = (s for s in workflow_scripts(TRIAGE_WORKFLOW.read_text(encoding="utf-8")) if "const AREA_RULES =" in s)
    payload = {
        "script": script,
        "samples": json.loads(args.sample.read_text(encoding="utf-8")),
        "config": json.loads((ROOT / ".github/review-routing.json").read_text(encoding="utf-8")),
        "simulate": args.simulate,
    }
    subprocess.run(["node", "-e", NODE], input=json.dumps(payload), text=True, cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
