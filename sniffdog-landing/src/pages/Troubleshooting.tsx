import { Code } from '../components/ui';
import { Article, H } from './Guides';

const SNIFFDOG = (
  <p>
    Sniffdog is free and open source. Run <code>sniffdog</code> and it reads your cluster without changing it, then shows
    the most urgent problem with its likely cause and a next step. That needs no API key. With a model key it can propose
    a fix and, where the workload and the change allow it, test the fix on a copy of the Deployment next to an unchanged
    copy before the original changes. <a href="/docs/install">Get started</a>.
  </p>
);

export function OomKilled({ path }: { path: string }) {
  return (
    <Article path={path} title="OOMKilled: raise the memory limit, or is it a leak?"
      lead="A container that is OOMKilled tried to use more memory than it is allowed. A higher limit fixes that only if the limit was the problem. Here is how to tell.">
      <section>
        <H id="meaning">What OOMKilled means</H>
        <p>
          The container went over its memory limit and the Linux kernel killed it. Kubernetes records the reason as{' '}
          <code>OOMKilled</code> with exit code 137, which is 128 plus signal 9 (<code>SIGKILL</code>). Exit code 137 on
          its own only says the process was killed, so check the reason as well.
        </p>
        <Code label="Terminal" code={String.raw`kubectl describe pod <pod> -n shop
# Last State: Terminated   Reason: OOMKilled   Exit Code: 137

kubectl get pod <pod> -n shop -o jsonpath='{range .status.containerStatuses[*]}{.name}{"  "}{.lastState.terminated.reason}{"\n"}{end}'`} />
        <p>
          A pod shown as <code>Evicted</code> is a different problem: the node ran short of memory and removed it. Raising
          that container’s limit does not help. Look at its memory request and at what else runs on the node.
        </p>
      </section>
      <section>
        <H id="leak-or-limit">Leak, or a limit that is too low?</H>
        <p>Look at memory over several hours, across a few restarts:</p>
        <Code label="PromQL" code={'container_memory_working_set_bytes{namespace="shop", pod=~"checkout-.*", container="app"}'} />
        <ul>
          <li><strong>It climbs steadily while traffic is flat,</strong> restart after restart. That is a leak or a cache with no bound. A higher limit only delays the next kill.</li>
          <li><strong>It rises after start, then levels off close to the limit.</strong> The service needs more than it was given.</li>
          <li><strong>It jumps with load or with particular requests.</strong> Memory is tied to the work in flight: limit concurrency or payload size, or give it room for the peak.</li>
        </ul>
        <p>The rate of growth helps with the first case:</p>
        <Code label="PromQL" code={'deriv(container_memory_working_set_bytes{namespace="shop", pod=~"checkout-.*", container="app"}[30m])'} />
        <p>
          A new process warming its caches also climbs for a while. Watch long enough to see whether it levels off before
          you call it a leak.
        </p>
      </section>
      <section>
        <H id="limit">If the limit is too low</H>
        <p>
          Set the request near what the service normally uses, and the limit above the peak you have measured, with room to
          spare. Dry-run the change first. Applying it restarts the pods.
        </p>
        <Code label="Terminal" code={'kubectl set resources deployment/checkout -n shop -c app \\\n  --requests=memory=768Mi --limits=memory=1Gi --dry-run=server'} />
        <p>
          If the Deployment is managed from Git, with Argo CD or Flux, make the change there, or it can be reverted. Also
          check what your runtime believes it may use: the JVM’s <code>-XX:MaxRAMPercentage</code>, Node’s{' '}
          <code>--max-old-space-size</code> and Go’s <code>GOMEMLIMIT</code> should leave room under the container limit.
        </p>
      </section>
      <section>
        <H id="leak">If it is a leak</H>
        <p>
          Find when it started. <code>kubectl rollout history deployment/checkout -n shop</code> shows the releases. If the
          growth began with one of them, <a href="/guides/kubernetes-rollback">roll it back</a> and debug at your own pace.
          Otherwise look for a cache or queue with no size limit, and take a heap profile.
        </p>
      </section>
      <section>
        <H id="check">Check that the fix worked</H>
        <p>
          A pod that has just restarted always looks healthy, so a quiet first hour proves little. For a leak, watch
          whether the growth has stopped. Better, compare the fixed version with an unchanged copy under the same traffic,
          as in <a href="/guides/verify-kubernetes-fix">how to verify that a Kubernetes fix worked</a>.
        </p>
        {SNIFFDOG}
      </section>
    </Article>
  );
}

export function KubernetesRollback({ path }: { path: string }) {
  return (
    <Article path={path} title="How to roll back a Kubernetes deployment"
      lead="Rolling a Deployment back takes one command. This guide covers that command, what it does not bring back, and how to stop GitOps from undoing your undo.">
      <section>
        <H id="rollback">Roll back to an earlier revision</H>
        <Code label="Terminal" code={`kubectl rollout history deployment/checkout -n shop
kubectl rollout history deployment/checkout -n shop --revision=3   # what that revision runs

kubectl rollout undo deployment/checkout -n shop                   # the previous revision
kubectl rollout undo deployment/checkout -n shop --to-revision=3   # a particular one
kubectl rollout status deployment/checkout -n shop`} />
        <p>Kubernetes keeps ten old revisions by default (<code>revisionHistoryLimit</code>).</p>
      </section>
      <section>
        <H id="not-restored">What a rollback does not restore</H>
        <p>
          A revision is the Deployment’s pod template: image, environment, resources, command and probes. A rollback does
          not restore the replica count, the contents of a ConfigMap or Secret, a Service, or a database migration.
        </p>
        <p>There is no general <code>kubectl undo</code>. Before you edit something without revisions, keep a copy:</p>
        <Code label="Terminal" code={`kubectl get configmap app-config -n shop -o yaml > before.yaml
# to restore: delete the resourceVersion line from before.yaml, then
kubectl replace -f before.yaml`} />
      </section>
      <section>
        <H id="argo">When Argo CD reverts your change</H>
        <p>
          With automated sync and self-heal on, Argo CD puts the cluster back to what Git says within seconds, including
          after your rollback. The lasting fix is to revert the commit in Git. If you must act on the cluster first, turn
          self-heal off for that application, and turn it on again once Git is right:
        </p>
        <Code label="Terminal" code={`argocd app set shop-app --self-heal=false
# ... roll back, then fix Git ...
argocd app set shop-app --self-heal`} />
        <p>If another application or an ApplicationSet manages this one, it may put the setting back.</p>
      </section>
      <section>
        <H id="try">Make a change that undoes itself</H>
        <p>
          For a change you are not sure about, <code>sniffdog try</code> runs your command and puts an undo on a timer. It
          is part of the free, open-source CLI.
        </p>
        <Code label="Terminal" code="sniffdog try -- kubectl -n shop set env deployment/checkout POOL_SIZE=40" />
        <p>
          The change reverts after ten minutes unless you keep it. While you watch, it is undone at once if new pods
          crash-loop, cannot start or are OOMKilled. It covers Deployments, StatefulSets, DaemonSets, ConfigMaps, Services
          and autoscalers. Secrets are not undone, and a Helm release’s own record is not rolled back. Argo CD self-heal can
          still revert the change before the timer does.
        </p>
      </section>
      <section>
        <H id="check">Did the rollback help?</H>
        <p>
          An incident can end on its own while you are rolling back. See{' '}
          <a href="/guides/verify-kubernetes-fix">how to verify that a Kubernetes fix worked</a>.
        </p>
        {SNIFFDOG}
      </section>
    </Article>
  );
}

export function CrashLoopBackOff({ path }: { path: string }) {
  return (
    <Article path={path} title="CrashLoopBackOff: how to find the cause"
      lead="CrashLoopBackOff is not the fault. It means a container keeps exiting, and Kubernetes is waiting longer before each restart. The cause is in how it exited.">
      <section>
        <H id="commands">Three commands to start with</H>
        <Code label="Terminal" code={`kubectl logs <pod> -n shop -c app --previous     # what it said before it exited
kubectl describe pod <pod> -n shop               # exit code, reason and events
kubectl get events -n shop --sort-by=.lastTimestamp`} />
        <p>
          <code>--previous</code> matters: without it you see the logs of the new attempt, which may not have failed yet.
        </p>
      </section>
      <section>
        <H id="exit-codes">Read the exit code</H>
        <ul>
          <li><strong>0:</strong> the command finished. A Deployment restarts it anyway, so check that the container runs something that stays up.</li>
          <li><strong>1 or another small number:</strong> the application stopped with an error. The previous logs usually say why.</li>
          <li><strong>126 or 127:</strong> the command cannot be run, or does not exist in the image.</li>
          <li><strong>137:</strong> killed. If the reason is <code>OOMKilled</code>, see <a href="/guides/oomkilled">raise the limit or fix a leak</a>.</li>
          <li><strong>139:</strong> the process crashed with a segmentation fault.</li>
          <li><strong>143:</strong> the process was asked to stop, for example after a failed liveness probe.</li>
        </ul>
      </section>
      <section>
        <H id="causes">Common causes</H>
        <ul>
          <li>A missing or wrong setting: an environment variable, a flag, a value in a mounted file.</li>
          <li>Something it needs at start is unreachable: a database, a DNS name, another service.</li>
          <li>A liveness probe that is too strict for a slow start. A <code>startupProbe</code> gives it time.</li>
          <li>File permissions or a read-only filesystem.</li>
          <li>A bad release.</li>
        </ul>
        <p>
          A ConfigMap or Secret that does not exist usually shows as <code>CreateContainerConfigError</code> instead,
          because the container never starts.
        </p>
      </section>
      <section>
        <H id="release">If it began with a deploy</H>
        <p>
          <a href="/guides/kubernetes-rollback">Roll back first</a>, then find the cause without the pressure.
        </p>
        {SNIFFDOG}
      </section>
    </Article>
  );
}
