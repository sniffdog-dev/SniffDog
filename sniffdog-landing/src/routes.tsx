import { About } from './pages/About';
import type { ReactElement } from 'react';
import { Bloodhound } from './pages/Bloodhound';
import { Features } from './pages/Features';
import { ClaudeCodeK8s, GuidesHome, VerifyFix, WhatIsAiSre } from './pages/Guides';
import { Home } from './pages/Home';
import { AgentsDoc, ClaudeCodeDoc, CliDoc, DocsHome, InstallDoc, McpDoc, MemoryDoc, TroubleshootingDoc, VerificationDoc } from './pages/Docs';
import { NotFound } from './pages/NotFound';
import { CrashLoopBackOff, ImagePullBackOff, KubernetesRollback, OomKilled, PodPending, ReadinessProbe } from './pages/Troubleshooting';
import { OutageLog } from './pages/OutageLog';
import { Outages } from './pages/Outages';
import { Pricing } from './pages/Pricing';
import { Vision } from './pages/Vision';
import { Privacy } from './pages/Privacy';
import { Terms } from './pages/Terms';
import { Refunds } from './pages/Refunds';
import { Status } from './pages/Status';
import { Support } from './pages/Support';

export type Route = {
  path: string;
  title: string; // the <title>: what a search result shows
  description: string; // the meta description: the snippet under it
  kind: 'home' | 'doc' | 'guide' | 'page' | 'error';
  crumb?: string;
  image?: string; // what a shared link shows, when it is not the site's own picture
  imageAlt?: string; // that picture in words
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
    updated: '2026-12-23',
    path: '/docs', kind: 'doc', crumb: 'Docs',
    title: 'Sniffdog docs: install, integrations and CLI reference',
    description: 'Get started with Sniffdog: install it, connect Claude Code, Cursor and other AI agents, and see how it tests a Kubernetes fix before you ship it.',
    render: (p) => <DocsHome path={p} />,
  },
  {
    updated: '2026-12-23',
    path: '/docs/install', kind: 'doc', crumb: 'Install and first run',
    title: 'Install Sniffdog on macOS, Linux and Windows',
    description: 'Get started free: install the Sniffdog CLI with one command, connect a model API key and run your first Kubernetes investigation in about five minutes.',
    render: (p) => <InstallDoc path={p} />,
  },
  {
    updated: '2026-12-23',
    path: '/docs/claude-code', kind: 'doc', crumb: 'Claude Code',
    title: 'Claude Code plugin: ship Kubernetes fixes with proof',
    description: 'The Sniffdog plugin for Claude Code tests Claude’s Kubernetes fixes on a copy of your workload and stops changes to a live cluster that were not tested.',
    render: (p) => <ClaudeCodeDoc path={p} />,
  },
  {
    updated: '2026-12-23',
    path: '/docs/mcp', kind: 'doc', crumb: 'Cursor, VS Code, Codex and more',
    title: 'Kubernetes MCP server for Cursor, VS Code, Codex, Gemini CLI and more',
    description: 'Add Sniffdog as an MCP server in Cursor, VS Code, Windsurf, OpenAI Codex, Gemini CLI, Cline or Zed. Your agent finds the cause, submits a fix for testing and reads the verdict.',
    render: (p) => <McpDoc path={p} />,
  },
  {
    updated: '2026-12-23',
    path: '/docs/agents', kind: 'doc', crumb: 'For AI agents',
    title: 'Sniffdog for AI agents: find and test Kubernetes fixes',
    description: 'How an AI agent uses Sniffdog: which tool to call first, how to submit a Kubernetes fix, what each verdict means, and what only a person may do.',
    render: (p) => <AgentsDoc path={p} />,
  },
  {
    updated: '2026-12-23',
    path: '/docs/verification', kind: 'doc', crumb: 'How verification works',
    title: 'How Sniffdog verifies a Kubernetes fix',
    description: 'Sniffdog tests each Kubernetes fix on a copy of the workload next to an unchanged copy under the same traffic, and gives you a verdict before the original is changed.',
    render: (p) => <VerificationDoc path={p} />,
  },
  {
    updated: '2026-12-23',
    path: '/docs/memory', kind: 'doc', crumb: 'Memory',
    title: 'Memory: fix history and notes that shorten the next incident',
    description: 'Sniffdog remembers every fix and its verdict, and keeps notes about your systems per cluster. Stored on your machine, with secrets redacted.',
    render: (p) => <MemoryDoc path={p} />,
  },
  {
    updated: '2026-12-23',
    path: '/docs/cli', kind: 'doc', crumb: 'CLI reference',
    title: 'Sniffdog CLI reference: commands and environment variables',
    description: 'Every Sniffdog command, from the on-call agent and fix tracking to agent verification and teams, plus the environment variables the CLI reads.',
    render: (p) => <CliDoc path={p} />,
  },
  {
    updated: '2026-12-23',
    path: '/docs/troubleshooting', kind: 'doc', crumb: 'Troubleshooting',
    title: 'Sniffdog troubleshooting: Prometheus, cluster, permissions',
    description: 'What to do when Sniffdog can’t find Prometheus, can’t reach the cluster, blocks a fix or couldn’t tell, and when your editor doesn’t show its tools.',
    render: (p) => <TroubleshootingDoc path={p} />,
  },
  {
    updated: '2026-12-23',
    path: '/features', kind: 'page',
    title: 'Sniffdog features: find the cause, prove the fix, ship with confidence',
    description: 'Everything in Sniffdog: Kubernetes incident investigation, fix verification on a copy of your workload, fix tracking with tamper-evident receipts, memory, GitOps, and proof for AI-agent fixes.',
    render: () => <Features />,
  },
  {
    updated: '2026-12-22',
    path: '/about', kind: 'page', image: '/og-about.jpg',
    imageAlt: 'A lit window in an apartment building at night, with someone working at a laptop inside.',
    title: 'About Sniffdog',
    description: 'Sniffdog is built by a small team working on one problem: making production fixes something you can test before you trust them.',
    render: () => <About />,
  },
  {
    updated: '2026-12-22',
    path: '/bloodhound', kind: 'page', image: '/og-bloodhound.png',
    title: 'bloodhound, a model for Kubernetes operations | Sniffdog',
    description: 'bloodhound is Sniffdog’s own model for Kubernetes operations, now in training. Read its model card: intended use, evaluation criteria, safeguards and limitations.',
    render: () => <Bloodhound />,
  },
  {
    updated: '2026-12-22',
    path: '/vision', kind: 'page',
    title: 'Sniffdog vision and roadmap',
    description: 'Where Sniffdog is going: what you can use today and what is coming next.',
    render: () => <Vision />,
  },
  {
    updated: '2026-12-22',
    path: '/outages', kind: 'page',
    title: 'Kubernetes outage tests | Sniffdog',
    description: 'Five public Kubernetes outages rebuilt on test clusters, with what Sniffdog found. Misses included.',
    render: () => <Outages />,
  },
  {
    updated: '2026-12-22',
    path: '/outages/log', kind: 'page',
    title: 'Outage test history | Sniffdog',
    description: 'Test history for the rebuilt Kubernetes outages, including misses.',
    render: () => <OutageLog />,
  },
  {
    updated: '2026-12-22',
    path: '/guides', kind: 'guide', crumb: 'Guides',
    title: 'Kubernetes guides: OOMKilled, rollbacks, AI SRE agents',
    description: 'Fix OOMKilled, CrashLoopBackOff, ImagePullBackOff, Pending pods and failing readiness probes, roll back a deployment, and run AI agents on Kubernetes safely.',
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
    updated: '2026-12-23',
    path: '/guides/verify-kubernetes-fix', kind: 'guide', crumb: 'Verify a Kubernetes fix',
    title: 'How to verify that a Kubernetes fix actually worked',
    description: 'Why before-and-after metrics mislead, and how to test a Kubernetes fix against an unchanged copy with Prometheus, dry runs and guardrails.',
    render: (p) => <VerifyFix path={p} />,
  },
  {
    updated: '2026-12-23',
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
    updated: '2026-12-22',
    path: '/guides/crashloopbackoff', kind: 'guide', crumb: 'CrashLoopBackOff',
    title: 'CrashLoopBackOff in Kubernetes: how to find the cause',
    description: 'CrashLoopBackOff means a container keeps exiting. Find the cause with previous logs, exit codes and events, and fix the common ones.',
    render: (p) => <CrashLoopBackOff path={p} />,
  },
  {
    updated: '2026-12-23',
    path: '/guides/imagepullbackoff', kind: 'guide', crumb: 'ImagePullBackOff',
    title: 'ImagePullBackOff in Kubernetes: causes and fixes',
    description: 'What ImagePullBackOff and ErrImagePull mean, how to read the pull error, and how to fix a wrong tag, a missing pull secret, a rate limit or a registry the node cannot reach.',
    render: (p) => <ImagePullBackOff path={p} />,
  },
  {
    updated: '2026-12-22',
    path: '/guides/pod-pending', kind: 'guide', crumb: 'Pod stuck in Pending',
    title: 'Kubernetes pod stuck in Pending: how to find out why',
    description: 'Read the FailedScheduling message, see why a pod is Pending with “Insufficient cpu” on idle nodes, and fix taints, node selectors and unbound volumes.',
    render: (p) => <PodPending path={p} />,
  },
  {
    updated: '2026-12-22',
    path: '/guides/readiness-probe-failed', kind: 'guide', crumb: 'Readiness probe failed',
    title: 'Readiness probe failed: why a running pod gets no traffic',
    description: 'What connection refused, 404, 503 and timeout mean in a failed readiness probe, how to test it yourself, and why the pod is running but not ready.',
    render: (p) => <ReadinessProbe path={p} />,
  },
  {
    updated: '2026-12-23',
    path: '/pricing', kind: 'page',
    title: 'Sniffdog pricing: free to start, Team plan $199 a month',
    description: 'Sniffdog is free and open source under Apache-2.0. The Team plan is $199 a month for 10 people, with a 14-day free trial and no card required.',
    render: () => <Pricing />,
  },
  {
    updated: '2026-12-23',
    path: '/privacy', kind: 'page',
    title: 'Privacy Policy | Sniffdog',
    description: 'What Sniffdog collects, what it never collects, and how to turn off usage statistics or delete your data. The free product sends us no names, logs, prompts or code; the Team plan stores your team’s fix records.',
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
    updated: '2026-12-23',
    path: '/refunds', kind: 'page',
    title: 'Refund policy | Sniffdog',
    description: 'Team plan refunds: a free 14-day trial without a card, then a full refund within 14 days of your first payment, no questions.',
    render: () => <Refunds />,
  },
  {
    updated: '2026-12-23',
    path: '/support', kind: 'page',
    title: 'Support | Sniffdog',
    description: 'Get help with Sniffdog: something that does not work, your plan, card and invoices, cancelling, logins, your data, and reporting a security problem.',
    render: () => <Support />,
  },
  {
    updated: '2026-12-23',
    path: '/status', kind: 'page',
    title: 'Status | Sniffdog',
    description: 'Whether the hosted Sniffdog Team service is working right now, checked every 5 minutes.',
    render: () => <Status />,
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
