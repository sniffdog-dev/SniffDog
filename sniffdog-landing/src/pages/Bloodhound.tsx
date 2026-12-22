// The launch page for our own model, before the model. Outcomes only: no method, no dates, no results before there are any to stand behind.
import { Ending } from '../components/Ending';
import { Launch } from '../components/Launch';
import { ModelCard } from '../components/ModelCard';

export function Bloodhound() {
  return (
    <>
      <Launch />
      <ModelCard />
      <Ending />
    </>
  );
}
