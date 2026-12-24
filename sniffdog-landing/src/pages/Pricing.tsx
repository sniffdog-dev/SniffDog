import { useEffect, useState, useSyncExternalStore, type ReactNode } from 'react';
import { askAbout, checkoutOptions, hasTeam, type CheckoutOptions, type TeamState } from '../checkout';
import { CHECKOUT_FROM, FOUNDING, PADDLE, PRICING_FAQ, TEAM_PRICE } from '../content';

const INCLUDED = [
  'Read-only incident investigation with fix proposals',
  'Fix verification on a copy of your workload, next to an unchanged copy',
  'Claude Code plugin and MCP server for Cursor, VS Code and Windsurf',
  'GitOps pull requests with tamper-evident receipts',
  'Fix memory and notes, stored in your environment',
  'Unlimited clusters, users and fixes',
  'The source code, under Apache-2.0',
];

const TEAM = [
  'Everything in Free',
  'One shared history of fixes, verdicts, receipts, comments and approvals',
  'Teammates approve and run each other’s fixes with their own cluster access',
  'Suggestions that get better with your whole team’s history',
  'Change values encrypted with a key only your team holds',
  'See every request your machine sends; staff can read your records only with your admin’s approval, and every read is logged',
  'Incident rooms, hand-offs and questions between people and AI agents',
  'Team guard policy and shared fix history for your agents',
  'Temporary changes with a reason and an end time; Argo CD leaves them alone until they are undone',
  'A card for each service: what is changed for now and what was already ruled out, for your people and AI agents',
  'Agent scorecard across the team; agent keys free',
  'Room for 200 MB of fixes, changes and history (up to 50 MB in a trial); when it is full, new records wait on your machines',
  'Email support at hello@sniffdog.dev',
];

const COMMITMENTS = [
  { t: 'At least 30 days’ notice', d: 'Prices are published on this page at least 30 days before any charge applies.' },
  { t: 'No automatic charges', d: 'A trial needs no card, and you are never billed without choosing a plan.' },
  { t: 'Open source stays open', d: 'What has been released under Apache-2.0 remains available under it.' },
  { t: 'Your data stays yours', d: 'After a trial or cancellation, your team is read-only for 30 days so an admin can export everything.' },
];

const opens = new Date(`${CHECKOUT_FROM}T00:00:00Z`).toLocaleDateString('en-GB', { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' });
// The trial starts itself: a confirmation link goes to the work email, and opening it creates the team (no card).
const TRIAL_ACTION = 'https://api.sniffdog.dev/v1/trial';

function TrialForm({ days }: { days: number }) {
  return (
    <form className="trial-form" method="post" action={TRIAL_ACTION}>
      <label>Team name<input name="team" required maxLength={60} autoComplete="organization" placeholder="Acme SRE" /></label>
      <label>Work email<input name="email" type="email" required maxLength={254} autoComplete="email" placeholder="you@company.com" /></label>
      <button className="button" type="submit">Start a {days}-day Team trial</button>
    </form>
  );
}
const paddleReady = Boolean(PADDLE.clientToken && PADDLE.monthlyPriceId && PADDLE.yearlyPriceId);
const opensAt = Date.parse(`${CHECKOUT_FROM}T00:00:00Z`);

/** Whether to show the checkout: decided in the browser after the page loads, so the prerendered page (built before
 * the opening day) and the live one agree, and the checkout appears on the opening day without a new deploy. */
const noSubscription = () => () => {};

function useCheckoutOpen(): boolean {
  return useSyncExternalStore(noSubscription, () => paddleReady && Date.now() >= opensAt, () => false);
}

/** The same way: what the link says is only known in the browser, never in the prerendered page. */
function useTeamLink(): boolean {
  return useSyncExternalStore(noSubscription, () => hasTeam(window.location.search), () => false);
}

/** What a team that somebody wants to pay for has already; null for one that waits for a plan. */
function planned({ state, name }: TeamState): ReactNode {
  const team = name ? `“${name}”` : 'This team';
  if (state === 'paid') return <><strong>{team} already has a plan.</strong> An admin opens its billing page with <code>sniffdog team plan --open</code>.</>;
  if (state === 'card') {
    return <><strong>{team} already has a plan; its last payment failed.</strong> An admin changes the card with <code>sniffdog team plan --open</code>.
      Please don’t buy a second one.</>;
  }
  if (state === 'paused') {
    return <><strong>{team} already has a plan, which is paused.</strong> Write to <a href="mailto:hello@sniffdog.dev">hello@sniffdog.dev</a> and we
      start it again.</>;
  }
  return null;
}

type PaddleJs = { Environment: { set(env: string): void };
  Initialize(o: { token: string; eventCallback: (e: { name?: string }) => void }): void;
  Checkout: { open(o: CheckoutOptions): void } };

let paddleLoading: Promise<PaddleJs> | null = null;
let onPaid = () => {};
function loadPaddle(): Promise<PaddleJs> {
  paddleLoading ??= new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = 'https://cdn.paddle.com/paddle/v2/paddle.js';
    s.async = true;
    s.onload = () => {
      const p = (window as unknown as { Paddle: PaddleJs }).Paddle;
      if (PADDLE.environment === 'sandbox') p.Environment.set('sandbox');
      p.Initialize({ token: PADDLE.clientToken, eventCallback: (e) => { if (e.name === 'checkout.completed') onPaid(); } });
      resolve(p);
    };
    s.onerror = () => { paddleLoading = null; reject(new Error('checkout could not load')); };
    document.head.appendChild(s);
  });
  return paddleLoading;
}

function TeamCard() {
  const [yearly, setYearly] = useState(false);
  const [problem, setProblem] = useState('');
  const [paid, setPaid] = useState(false);
  const checkoutReady = useCheckoutOpen();
  const linked = useTeamLink();
  const [team, setTeam] = useState<TeamState | null>(null); // null: not answered yet
  useEffect(() => {
    if (linked) void askAbout(window.location.search).then(setTeam);
  }, [linked]);
  const has = team && planned(team);
  const keeping = linked && team?.state !== 'gone';
  const subscribe = () => {
    setProblem('');
    onPaid = () => setPaid(true);
    loadPaddle()
      .then((p) => p.Checkout.open(checkoutOptions(window.location.search,
        yearly ? PADDLE.yearlyPriceId : PADDLE.monthlyPriceId, { monthly: !yearly })))
      .catch(() => setProblem('The checkout could not load. Try again, or email hello@sniffdog.dev.'));
  };
  return (
    <div className="plan" id="team">
      <p className="plan-name">Team</p>
      <p className="plan-price">
        <span>${yearly ? TEAM_PRICE.yearly.toLocaleString('en-US') : TEAM_PRICE.monthly}</span> {yearly ? 'a year' : 'a month'}
      </p>
      <p className="plan-note founding">
        Founding offer: the first {FOUNDING.teams} teams pay ${FOUNDING.monthly} a month for their
        first {FOUNDING.months} months (monthly plan, code <code>{FOUNDING.code}</code>).{' '}
        <a href={`?code=${FOUNDING.code}#team`}>Use it</a>
      </p>
      <div className="switch" role="group" aria-label="Billing period">
        <button type="button" aria-pressed={!yearly} onClick={() => setYearly(false)}>Monthly</button>
        <button type="button" aria-pressed={yearly} onClick={() => setYearly(true)}>Yearly (2 months free)</button>
      </div>
      <p className="plan-for">
        {TEAM_PRICE.people} people included, then ${TEAM_PRICE.extraPerson} a month per extra person. With a yearly plan,
        someone you add is charged right away for the rest of the year. Put your whole team on one fix history.
      </p>
      {paid ? (
        <p className="plan-note" role="status">
          <strong>Thank you. Your payment went through.</strong>{' '}
          {keeping ? 'Your team is on the Team plan within a minute, with everything it recorded.' : 'We are sending you an email with what to do next.'}{' '}
          <a href="/support#billing">Card, invoices and cancelling</a>
        </p>
      ) : has ? (
        <p className="plan-note" role="status">{has}</p>
      ) : (
        <>
          {linked && !keeping && (
            <p className="plan-note" role="status">
              <strong>This team was deleted.</strong> Subscribing starts a new, empty team.
            </p>
          )}
          {keeping && (
            <p className="plan-note" role="status">
              <strong>You are keeping your team.</strong> Everyone keeps their access, and everything your team recorded stays.
              {!checkoutReady && ` Subscriptions open on ${opens}: this link works from then on.`}
            </p>
          )}
          {checkoutReady && <button className="button" type="button" onClick={subscribe} disabled={linked && !team}>{keeping ? 'Subscribe with this team' : 'Subscribe'}</button>}
          {!linked && <TrialForm days={TEAM_PRICE.trialDays} />}
        </>
      )}
      {problem && <p className="plan-note" role="alert">{problem}</p>}
      {!linked && !paid && <p className="plan-note">
        {checkoutReady
          ? `Or start with a ${TEAM_PRICE.trialDays}-day free trial, no card required: we email you a link, and your team is ready when you open it.`
          : `${TEAM_PRICE.trialDays}-day free trial, no card required: we email you a link, and your team is ready when you open it. Subscriptions open on ${opens}.`}
      </p>}
      {!linked && !paid && checkoutReady && <p className="plan-note">
        Do you have a trial or a team already? Let an admin run <code>sniffdog team plan --open</code> and subscribe from
        there: then the plan goes to that team.
      </p>}
      <ul>
        {TEAM.map((i) => <li key={i}>{i}</li>)}
      </ul>
      <dl>
        {COMMITMENTS.map((c) => <div key={c.t}><dt>{c.t}</dt><dd>{c.d}</dd></div>)}
      </dl>
    </div>
  );
}

export function Pricing() {
  return (
    <>
      <section className="frame hero pricing-hero">
        <h1>Free for you. Shared for your team.</h1>
        <p className="lead">
          Start free with the open-source product. Move your team to one fix history with Team: ${TEAM_PRICE.monthly} a
          month for {TEAM_PRICE.people} people, with a {TEAM_PRICE.trialDays}-day free trial and no card required.
        </p>
      </section>

      <section className="frame plans" aria-label="Plans">
        <div className="plan plan-current">
          <p className="plan-name">Free</p>
          <p className="plan-price"><span>$0</span> open source, Apache-2.0</p>
          <p className="plan-for">For anyone running Kubernetes, including in production.</p>
          <a className="button" href="/docs/install">Get started free</a>
          <ul>
            {INCLUDED.map((i) => <li key={i}>{i}</li>)}
          </ul>
          <p className="plan-note">
            You pay your model provider directly for the tokens you use. Every answer shows its cost, and a session
            budget caps spending.
          </p>
        </div>
        <TeamCard />
      </section>

      <section className="frame block" id="pricing-faq" aria-labelledby="pricing-faq-title">
        <h2 id="pricing-faq-title">Pricing questions</h2>
        <div className="faq">
          {PRICING_FAQ.map((f) => (
            <details key={f.q}>
              <summary>{f.q}</summary>
              <p>{f.a}</p>
            </details>
          ))}
        </div>
        <p className="note">
          See the <a href="/terms">license and terms</a>. Questions about pricing:{' '}
          <a href="mailto:hello@sniffdog.dev">hello@sniffdog.dev</a>.
        </p>
      </section>
    </>
  );
}
