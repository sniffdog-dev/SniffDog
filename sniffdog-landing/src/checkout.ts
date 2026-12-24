/** What the pricing page passes to Paddle's checkout, read from the link the person followed.
 *
 * `?team=t_....<signature>`, the link shown with a trial, names the team the subscription pays for (it keeps the team
 * and everything it recorded), and
 * `?code=...` is a discount code sent with an offer. Anything malformed is left out rather than sent. */
export type CheckoutOptions = {
  items: Array<{ priceId: string; quantity: number }>;
  customData?: Record<string, string>;
  discountCode?: string;
};

const TEAM = /^t_[a-z2-7]{10}\.[0-9a-f]{32}$/;
/** Whether the person followed the link of a team they already have (its trial, or a plan that ended). */
export const hasTeam = (search: string) => TEAM.test(new URLSearchParams(search).get('team') ?? '');
/** What paying with that link would do: keep a team that waits for a plan, or nothing good (it has one), or start anew (it is gone). */
export type TeamState = { state: 'waiting' | 'paid' | 'card' | 'paused' | 'gone' | 'unknown'; name?: string };
export async function askAbout(search: string, ask: typeof fetch = fetch): Promise<TeamState> {
  try {
    const team = new URLSearchParams(search).get('team') ?? '';
    const r = await ask(`https://api.sniffdog.dev/v1/team?team=${encodeURIComponent(team)}`, { signal: AbortSignal.timeout(5000) });
    const said = (await r.json()) as TeamState;
    return ['waiting', 'paid', 'card', 'paused', 'gone'].includes(said.state) ? said : { state: 'unknown' };
  } catch {
    return { state: 'unknown' }; // then the page stays as it is, and whoever pays twice is told by email
  }
}
const CODE = /^[A-Za-z0-9]{1,32}$/; // what Paddle accepts as a code

// The discount codes we hand out are for the monthly plan (Paddle refuses them on another price).
export function checkoutOptions(search: string, priceId: string, plan: { monthly: boolean } = { monthly: true }): CheckoutOptions {
  const q = new URLSearchParams(search);
  const team = q.get('team') ?? '';
  const code = q.get('code') ?? '';
  return {
    items: [{ priceId, quantity: 1 }],
    ...(TEAM.test(team) ? { customData: { team_id: team } } : {}),
    ...(CODE.test(code) && plan.monthly ? { discountCode: code } : {}),
  };
}
