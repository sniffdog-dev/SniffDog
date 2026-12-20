import type { ReactElement } from 'react';
import { Features } from './pages/Features';
import { ClaudeCodeK8s, GuidesHome, VerifyFix, WhatIsAiSre } from './pages/Guides';
import { Home } from './pages/Home';
import { ClaudeCodeDoc, CliDoc, DocsHome, InstallDoc, McpDoc, MemoryDoc, VerificationDoc } from './pages/Docs';
import { NotFound } from './pages/NotFound';
import { CrashLoopBackOff, KubernetesRollback, OomKilled } from './pages/Troubleshooting';
import { OutageLog } from './pages/OutageLog';
import { Outages } from './pages/Outages';
import { Pricing } from './pages/Pricing';
import { Vision } from './pages/Vision';
import { Privacy } from './pages/Privacy';
import { Terms } from './pages/Terms';
import { Refunds } from './pages/Refunds';

export type Route = {
  path: string;
  title: string; // the <title>: what a search result shows
  description: string; // the meta description: the snippet under it
  kind: 'home' | 'doc' | 'guide' | 'page' | 'error';
  crumb?: string;
  updated: string; // when this page's content last changed (YYYY-MM-DD): sitemap lastmod and dateModified
  render: (path: string) => ReactElement;
};

export const ROUTES: Route[] = [
  {
    updated: '2026-12-20',
    path: '/', kind: 'home',
    title: 'Sniffdog: AI SRE agent for Kubernetes that tests its fixes',
    description: 'Free, open-source AI SRE agent for Kubernetes. Finds the likely cause of an incident, then tests the fix on a copy of your workload before you ship it.',
    render: () => <Home />,
  },
  {
    updated: '2026-12-18',
    path: '/docs', kind: 'doc', crumb: 'Docs',
    title: 'Sniffdog docs: install, integrations and CLI reference',
    description: 'Get started with Sniffdog: install it, connect Claude Code, Cursor and other AI agents, and see how it tests a Kubernetes fix before you ship it.',
    render: (p) => <DocsHome path={p} />,
  },
  {
    updated: '2026-12-18',
    path: '/docs/install', kind: 'doc', crumb: 'Install and first run',
    title: 'Install Sniffdog on macOS, Linux and Windows',
    description: 'Get started free: install the Sniffdog CLI with one command, connect a model API key and run your first Kubernetes investigation in about five minutes.',
    render: (p) => <InstallDoc path={p} />,
  },
  {
    updated: '2026-12-18',
    path: '/docs/claude-code', kind: 'doc', crumb: 'Claude Code',
    title: 'Claude Code plugin: ship Kubernetes fixes with proof',
    description: 'The Sniffdog plugin for Claude Code tests Claude’s Kubernetes fixes on a copy of your workload and flags kubectl and Helm write commands run from Claude’s shell.',
    render: (p) => <ClaudeCodeDoc path={p} />,
  },
  {
    updated: '2026-12-05',
    path: '/docs/mcp', kind: 'doc', crumb: 'Cursor, VS Code, Codex and more',
    title: 'Kubernetes MCP server for Cursor, VS Code, Codex, Gemini CLI and more',
    description: 'Add Sniffdog as an MCP server in Cursor, VS Code, Windsurf, OpenAI Codex, Gemini CLI, Cline or Zed. Your agent submits Kubernetes fixes and you read the verdicts.',
    render: (p) => <McpDoc path={p} />,
  },
  {
    updated: '2026-12-18',
    path: '/docs/verification', kind: 'doc', crumb: 'How verification works',
    title: 'How Sniffdog verifies a Kubernetes fix',
    description: 'Sniffdog tests each Kubernetes fix on a copy of the workload next to an unchanged copy under the same traffic, and gives you a verdict before the original is changed.',
    render: (p) => <VerificationDoc path={p} />,
  },
  {
    updated: '2026-12-18',
    path: '/docs/memory', kind: 'doc', crumb: 'Memory',
    title: 'Memory: fix history and notes that shorten the next incident',
    description: 'Sniffdog remembers every fix and its verdict, and keeps notes about your systems per cluster. Stored on your machine, with secrets redacted.',
    render: (p) => <MemoryDoc path={p} />,
  },
  {
    updated: '2026-12-05',
    path: '/docs/cli', kind: 'doc', crumb: 'CLI reference',
    title: 'Sniffdog CLI reference: commands and environment variables',
    description: 'Every Sniffdog command, from the on-call agent and fix tracking to agent verification and teams, plus the environment variables the CLI reads.',
    render: (p) => <CliDoc path={p} />,
  },
  {
    updated: '2026-12-18',
    path: '/features', kind: 'page',
    title: 'Sniffdog features: find the cause, prove the fix, ship with confidence',
    description: 'Everything in Sniffdog: Kubernetes incident investigation, fix verification on a copy of your workload, fix tracking with tamper-evident receipts, memory, GitOps, and proof for AI-agent fixes.',
    render: () => <Features />,
  },
  {
    updated: '2026-12-18',
    path: '/vision', kind: 'page',
    title: 'Sniffdog vision and roadmap',
    description: 'Where Sniffdog is going: what you can use today and what is coming next.',
    render: () => <Vision />,
  },
  {
    updated: '2026-12-19',
    path: '/outages', kind: 'page',
    title: 'Kubernetes outage tests | Sniffdog',
    description: 'Five public Kubernetes outages rebuilt on test clusters, with what Sniffdog found. Misses included.',
    render: () => <Outages />,
  },
  {
    updated: '2026-12-19',
    path: '/outages/log', kind: 'page',
    title: 'Outage test history | Sniffdog',
    description: 'Test history for the rebuilt Kubernetes outages, including misses.',
    render: () => <OutageLog />,
  },
  {
    updated: '2026-12-20',
    path: '/guides', kind: 'guide', crumb: 'Guides',
    title: 'Kubernetes guides: OOMKilled, rollbacks, AI SRE agents',
    description: 'Fix OOMKilled and CrashLoopBackOff, roll back a deployment, verify that a fix worked, and run AI agents on Kubernetes safely.',
    render: () => <GuidesHome />,
  },
  {
    updated: '2026-11-26',
    path: '/guides/what-is-an-ai-sre-agent', kind: 'guide', crumb: 'What is an AI SRE agent?',
    title: 'What is an AI SRE agent? How they work and what to require',
    description: 'What an AI SRE agent does, why correct diagnoses still lead to wrong fixes, and a checklist to apply before letting one change production.',
    render: (p) => <WhatIsAiSre path={p} />,
  },
  {
    updated: '2026-12-18',
    path: '/guides/verify-kubernetes-fix', kind: 'guide', crumb: 'Verify a Kubernetes fix',
    title: 'How to verify that a Kubernetes fix actually worked',
    description: 'Why before-and-after metrics mislead, and how to test a Kubernetes fix against an unchanged copy with Prometheus, dry runs and guardrails.',
    render: (p) => <VerifyFix path={p} />,
  },
  {
    updated: '2026-12-05',
    path: '/guides/claude-code-kubernetes', kind: 'guide', crumb: 'Claude Code and Kubernetes',
    title: 'Claude Code and Kubernetes: safe kubectl, plugin and MCP use',
    description: 'Give Claude Code read-only cluster access, guard kubectl and Helm changes with a hook, dry-run every change and test fixes on a copy.',
    render: (p) => <ClaudeCodeK8s path={p} />,
  },
  {
    updated: '2026-12-20',
    path: '/guides/oomkilled', kind: 'guide', crumb: 'OOMKilled',
    title: 'OOMKilled in Kubernetes: raise the limit or fix a leak?',
    description: 'What OOMKilled (exit code 137) means, how to tell a memory leak from a limit that is too low with kubectl and Prometheus, and how to fix each.',
    render: (p) => <OomKilled path={p} />,
  },
  {
    updated: '2026-12-20',
    path: '/guides/kubernetes-rollback', kind: 'guide', crumb: 'Roll back a deployment',
    title: 'How to roll back a Kubernetes deployment with kubectl',
    description: 'Roll a Deployment back with kubectl rollout undo, see what a rollback does not restore, and stop Argo CD from reverting your change.',
    render: (p) => <KubernetesRollback path={p} />,
  },
  {
    updated: '2026-12-20',
    path: '/guides/crashloopbackoff', kind: 'guide', crumb: 'CrashLoopBackOff',
    title: 'CrashLoopBackOff in Kubernetes: how to find the cause',
    description: 'CrashLoopBackOff means a container keeps exiting. Find the cause with previous logs, exit codes and events, and fix the common ones.',
    render: (p) => <CrashLoopBackOff path={p} />,
  },
  {
    updated: '2026-12-18',
    path: '/pricing', kind: 'page',
    title: 'Sniffdog pricing: free to start, Team plan $199 a month',
    description: 'Sniffdog is free and open source under Apache-2.0. The Team plan is $199 a month for 10 people, with a 14-day free trial and no card required.',
    render: () => <Pricing />,
  },
  {
    updated: '2026-12-13',
    path: '/privacy', kind: 'page',
    title: 'Privacy Policy | Sniffdog',
    description: 'What Sniffdog collects, what it never collects, and how to turn off usage statistics or delete your data. The free product sends us no cluster data, logs, prompts or code; the Team plan stores your team’s fix records.',
    render: () => <Privacy />,
  },
  {
    updated: '2026-12-05',
    path: '/terms', kind: 'page',
    title: 'License and terms: Sniffdog, Apache-2.0',
    description: 'Sniffdog is open source under the Apache License 2.0. The license, the name and logo, your data and paid plans.',
    render: () => <Terms />,
  },
  {
    updated: '2026-12-05',
    path: '/refunds', kind: 'page',
    title: 'Refund policy | Sniffdog',
    description: 'Team plan refunds: a free 14-day trial without a card, then a full refund within 14 days of your first payment, no questions.',
    render: () => <Refunds />,
  },
  {
    updated: '2026-11-26',
    path: '/404', kind: 'error',
    title: 'Page not found | Sniffdog',
    description: 'This page does not exist.',
    render: () => <NotFound />,
  },
];

export function findRoute(path: string): Route {
  const clean = path.replace(/\/index\.html$/, '').replace(/\/+$/, '') || '/';
  return ROUTES.find((r) => r.path === clean) ?? ROUTES[ROUTES.length - 1];
}
