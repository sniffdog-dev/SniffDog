const UPDATED = '23 December 2026';

const COLLECTED: Array<[string, string]> = [
  ['Registration (optional)', 'Your email address and, if you choose to provide them, your name and company. Sniffdog offers registration once, on the first interactive run, and you can skip it. It is never offered when telemetry is turned off or in non-interactive environments such as CI. You can register later with sniffdog register. We send one email to confirm the address is yours and send nothing further until it is confirmed.'],
  ['Usage statistics', 'A random install ID generated on your machine, the Sniffdog version, your operating system and processor architecture, and product events such as a session starting, a fix being submitted or a test completing. Events carry only short values, such as the model provider in use or a test’s outcome.'],
  ['Results of tested fixes', 'When a test of a fix ends: what was wrong, why, what kind of change was tested, and the verdict. Each is a word from a fixed list, for example “out of memory”, “memory limit too low”, “memory limit raised” and “proven”. Two numbers can go with them: how many times larger a limit, a request or the number of copies became, and by how many percent the watched metric got better or worse. We store these results without the install ID, the country or the day.'],
  ['Installation', 'One event each time you run the installer, with the version, operating system and processor architecture. It contains no install ID.'],
  ['Team trial request', 'The work email and team name you enter on the pricing page, to send the link that starts the trial and to create the team. We also write to it when the trial starts, shortly before it ends, when it has ended, and before the team’s data is deleted. One trial per address, however it is spelled, and at most three in 30 days for one company: we keep the address with the trial for that. Ask hello@sniffdog.dev to delete it.'],
  ['Request metadata', 'The country of each request, derived from your IP address by our hosting provider. We do not store IP addresses, with one exception: a team’s access log keeps the address from which a one-time login was used, so that its admins can spot a stranger. Otherwise they are used briefly to limit registration requests and prevent abuse.'],
];

const NEVER = [
  'Cluster, context, namespace, workload or service names',
  'Logs, events, metric readings or Prometheus queries',
  'Your prompts, the agent’s responses, or what a fix contains: names, images, commands and the values it sets',
  'Model API keys, kubeconfig credentials or any other secret',
  'Source code, manifests or Helm values',
];

const USES = [
  'Understanding how Sniffdog is used, and which platforms and versions to support',
  'Finding where people get stuck during setup, and deciding what to build next',
  'Improving Sniffdog with the results of tested fixes',
  'Contacting you about Sniffdog, such as changes to the product or to pricing',
];

const PROVIDERS: Array<[string, string]> = [
  ['Hosting and infrastructure', 'Hosts our website and services, including the Team plan service at team.sniffdog.dev in the United States, and stores the information described on this page.'],
  ['Email delivery', 'Delivers our email: the message that confirms your registered address, the link that starts a Team trial, notes about when a trial or plan ends, Team plan invitations, staff access requests to your team, and notes about changes to your team’s address, its passkeys or its deletion.'],
  ['Backup storage', 'Stores encrypted-at-rest backups of Team plan data, kept for 30 days.'],
  ['Payments', 'Sells the Team plan as merchant of record: handles payment, invoices and sales tax under its own terms.'],
];

const TEAM_DATA = [
  'People’s handles and names, and who may see which namespaces',
  'Fix records: the proposed change, its status, verdict, measured effect and evidence (with secrets redacted), the incident it was for, and the cluster’s name',
  'Comments, shares, assignments and inbox items',
  'The team journal: what each person tried, tuned or undid, including namespace and workload names',
  '`sniffdog try` change records, so a teammate can keep or undo a change',
  'Receipts and their hash chain',
  'Notes a person chose to share with the team, with the namespace and workload they are about',
  'Sign-offs: who asked for one, who signed or declined, a digest of the exact change made on the signer’s machine, and any comment',
  'Calls made before a test’s verdict (“it will work” or “it won’t”, and how sure), settled later by the fix’s own record',
  'Practice drill results: an opaque drill id, whether the answer was right, how many clues were opened and how long it took',
];

const TEAM_LIVE = [
  'Presence: which workloads each open session is looking at. Kept for ten minutes.',
  'The readings of a test as it runs: the measured metric on the copy with the fix and on the unchanged copy, so teammates can watch it. Kept for minutes after the test ends. What the fix changes is not in them.',
];

export function Privacy() {
  return (
    <section className="frame terms">
      <nav className="crumbs" aria-label="Breadcrumb"><a href="/">Home</a> <span aria-hidden="true">/</span> <span>Privacy</span></nav>
      <h1>Privacy Policy</h1>
      <p className="doc-lead">
        The open-source product runs entirely in your environment. No names, logs or code from it, and no values you set, are
        sent to us. The Team plan shares your team’s fix records through a service we host, as section 6 describes. This policy
        explains what we collect, why, and how you can turn it off or have it deleted.
      </p>
      <p className="doc-meta">Last updated {UPDATED}</p>
      <div className="terms-body">
        <section id="collect">
          <h2>1. Information we collect</h2>
          <div className="table-wrap">
            <table className="ref">
              <tbody>{COLLECTED.map(([k, v]) => <tr key={k}><th scope="row">{k}</th><td>{v}</td></tr>)}</tbody>
            </table>
          </div>
        </section>
        <section id="never">
          <h2>2. Information we never collect</h2>
          <p>Without the Team plan, none of this reaches us. Section 6 says what the Team plan stores.</p>
          <ul>{NEVER.map((n) => <li key={n}>{n}</li>)}</ul>
        </section>
        <section id="model-provider">
          <h2>3. Your model provider</h2>
          <p>
            Sniffdog sends requests directly to the model provider you configure (Anthropic, OpenAI, Groq, Google,
            OpenRouter or your own endpoint). We do not proxy or see this traffic. The provider receives your questions
            and the context the agent gathers to answer them: pod logs (with secrets redacted and output truncated),
            events, metric query results, workload settings (with values that look like credentials hidden) and saved
            notes. That data is governed by your provider’s terms, which you
            should review before using Sniffdog with a production cluster.
          </p>
        </section>
        <section id="use">
          <h2>4. How we use information</h2>
          <ul>{USES.map((u) => <li key={u}>{u}</li>)}</ul>
          <p>We do not sell your information or use it for advertising.</p>
        </section>
        <section id="service-providers">
          <h2>5. Service providers</h2>
          <p>
            We use a small number of service providers to operate Sniffdog. Each handles data under its own privacy
            policy:
          </p>
          <div className="table-wrap">
            <table className="ref">
              <tbody>{PROVIDERS.map(([k, v]) => <tr key={k}><th scope="row">{k}</th><td>{v}</td></tr>)}</tbody>
            </table>
          </div>
        </section>
        <section id="team">
          <h2>6. The Team plan</h2>
          <p>When your team uses the Team plan, its members’ Sniffdog installations send these to team.sniffdog.dev:</p>
          <ul>{TEAM_DATA.map((t) => <li key={t}>{t}</li>)}</ul>
          <p>
            Two more are sent while a session is open, and only held in the service’s memory: they are never written to
            disk, backed up or exported. Teammates who may see the fix or workload can see them while they last:
          </p>
          <ul>{TEAM_LIVE.map((t) => <li key={t}>{t}</li>)}</ul>
          <p>
            The environment values, command lines, probe commands and ConfigMap entries a fix sets, the descriptions of
            what they replace, and the snapshots kept for undo are encrypted on your machines with a key only your team
            holds, before they are sent. We store them but cannot read them. Other parts of a fix record stay readable,
            such as names, images, resource amounts, selectors, ports and network rules.
            The service never receives kubeconfigs, cluster credentials, model API keys or Git credentials, and never
            runs anything against your systems: fixes run on your team members’ machines, with their own access.
          </p>
          <h3>Check it yourself</h3>
          <p>
            Sniffdog Team is closed source, so you should not have to take our word for the above. Instead:
          </p>
          <ul>
            <li>
              <strong>See exactly what leaves your machine.</strong> Every request Sniffdog Team sends, with its full address and
              anything it carries, is also kept, readable, on your machine for 90 days (a request the service never
              answered is not). <code>sniffdog team sent</code> lists it, shows which values were
              locked with your team key and which were readable, and flags readable values that look like a secret.
              That flag is a best-effort check by patterns, not a guarantee. Your security team can compare these files
              with what their own proxy captured.
            </li>
            <li>
              <strong>We read your team’s records only when your admin approves.</strong> Sniffdog staff can read a
              team’s records only through an access request that one of the team’s admins approves with a passkey
              (fingerprint, face or screen lock). Access is read-only, ends after at most two hours, and every read is
              an entry in your team’s access log (<code>sniffdog team access log</code>). Values locked with your team
              key stay locked.
            </li>
            <li>
              <strong>We never hold your logins.</strong> The invite we send a new team is a one-time code: your first
              login turns it into a login only your machine holds. If anyone else used the code first, your login fails
              and your access log shows it. This makes misuse visible; it cannot make it impossible.
            </li>
            <li>
              <strong>A lost passkey is replaced by mail.</strong> If your only admin loses their passkey, we mail a link
              for a new one to your team’s address. After a change of that address we wait 7 days and tell the old one,
              which we keep for 30 days for that.
            </li>
          </ul>
          <p>
            The limits: whoever runs a server can technically read what is stored on it. We cannot change that, which is
            why the values your fixes change are encrypted with a key we never have, and why the product gives our staff
            no other way into your records than an approved, logged request.
          </p>
          <p>
            Journal entries are kept for 90 days. A team’s data is kept while its plan is active; when a subscription ends
            or a trial is not continued, the team becomes read-only for 30 days, during which an admin can export
            everything with <code>sniffdog team export</code>, and is then deleted. We write to the team’s address at
            least 7 days before. Backups are kept for 30 days more.
            Ask hello@sniffdog.dev to delete a team sooner.
          </p>
        </section>
        <section id="retention">
          <h2>7. Retention</h2>
          <p>
            We keep registration details and usage statistics until you ask us to delete them. Results of tested fixes carry no
            install ID, so we cannot find yours again to delete them; turning telemetry off stops new ones. On your machine, your
            install ID and registration are stored in <code>~/.sniffdog/install.json</code>.
          </p>
        </section>
        <section id="opt-out">
          <h2>8. Turning off telemetry</h2>
          <p>
            Set <code>SNIFFDOG_TELEMETRY=off</code> or <code>DO_NOT_TRACK=1</code> in your environment. This stops all
            usage statistics, including the installation event and the results of tested fixes, and Sniffdog will not offer
            registration.
          </p>
        </section>
        <section id="rights">
          <h2>9. Access, correction and deletion</h2>
          <p>
            Run <code>sniffdog unregister</code> to delete your email and this install’s usage records from our
            servers, and your registration from your machine. If we have just mailed that address, a scrambled copy of
            it is kept for up to a day, so it cannot be mailed over and over. You can also email{' '}
            <a href="mailto:hello@sniffdog.dev">hello@sniffdog.dev</a> from your registered address, or include the
            install ID from <code>~/.sniffdog/install.json</code>, and we will provide a copy of what we hold, correct
            it or delete it.
          </p>
        </section>
        <section id="website">
          <h2>10. This website</h2>
          <p>sniffdog.dev uses no cookies. Cloudflare, which delivers this site, counts page views with a small script that sets no
            cookies and does not identify visitors. The pricing page loads Paddle’s checkout only when you choose to subscribe.</p>
          <p>
            Your team’s page, which you open with <code>sniffdog team open</code>, sets one cookie that keeps you signed in there for up to
            12 hours. It is used for nothing else.
          </p>
        </section>
        <section id="changes">
          <h2>11. Changes to this policy</h2>
          <p>
            We publish changes on this page before they take effect and update the date above. See also our{' '}
            <a href="/terms">terms</a>.
          </p>
        </section>
        <section id="contact">
          <h2>12. Contact</h2>
          <p>
            Questions about this policy or your data: <a href="mailto:hello@sniffdog.dev">hello@sniffdog.dev</a>.
          </p>
        </section>
      </div>
    </section>
  );
}
