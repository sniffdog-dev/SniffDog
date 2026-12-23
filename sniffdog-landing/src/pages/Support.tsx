import { SOURCE_REPO } from '../content';

const MAIL = 'hello@sniffdog.dev';

/** Where to go when something is wrong: with the tool, the team or the bill. */
export function Support() {
  return (
    <section className="frame terms">
      <nav className="crumbs" aria-label="Breadcrumb"><a href="/">Home</a> <span aria-hidden="true">/</span> <span>Support</span></nav>
      <h1>Support</h1>
      <p className="doc-lead">
        Write to <a href={`mailto:${MAIL}`}>{MAIL}</a>. A person reads every message.
      </p>
      <div className="terms-body">
        <section>
          <h2>Something does not work</h2>
          <p>
            Run <code>sniffdog doctor</code> first. It checks the model, the cluster, your permissions and the metrics, and says what to do
            about each one that fails. If that does not solve it, send us what it prints.
          </p>
          <p>
            A bug in the open-source product can also go to <a href={`${SOURCE_REPO}/issues`}>GitHub issues</a>, where others can find the
            answer. Leave out names and logs you would not make public.
          </p>
        </section>
        <section id="billing">
          <h2>Plan, card and invoices</h2>
          <p>
            <code>sniffdog team plan</code> shows your plan and the days left in a trial. An admin runs <code>sniffdog team plan --open</code>{' '}
            to subscribe, or to open the billing page of a paid team: change the card, download invoices or cancel.
          </p>
          <p>
            After you cancel, the team keeps working until the end of the period you paid for. See the <a href="/refunds">refund policy</a>.
          </p>
        </section>
        <section id="access">
          <h2>Logins and teammates</h2>
          <p>
            Lost your login, or it expired? Any admin of your team makes a new one with <code>sniffdog team reissue &lt;name&gt;</code>.
            Give a second person admin rights early (<code>sniffdog team add &lt;name&gt; --admin</code>): we cannot log in to your team, so
            we cannot restore a login for its only admin.
          </p>
          <p>
            Keep a copy of your team key (<code>sniffdog team key --show</code>). We never have it, so we cannot recover it.
          </p>
        </section>
        <section id="data">
          <h2>Your data</h2>
          <p>
            <code>sniffdog team export --out team.sqlite3</code> gives an admin a copy of everything the team service holds. To delete a team
            at once, write to us. The <a href="/privacy">privacy policy</a> says what is kept and for how long.
          </p>
        </section>
        <section id="security">
          <h2>Report a security problem</h2>
          <p>
            Write to <a href={`mailto:${MAIL}?subject=Security`}>{MAIL}</a> with “Security” in the subject, and please do not open a public
            issue for it.
          </p>
        </section>
      </div>
    </section>
  );
}
