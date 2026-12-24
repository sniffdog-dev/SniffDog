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
          automatic syncs off for that application, and on again once Git is right. Turning only self-heal off is not
          enough: the next commit on the branch, for whatever application, puts your change back too.
        </p>
        <Code label="Terminal" code={`argocd app set shop-app --sync-policy none
# ... roll back, then fix Git ...
argocd app set shop-app --sync-policy automated --self-heal`} />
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
          because the container never starts. A pod that never gets that far is a different problem: see{' '}
          <a href="/guides/imagepullbackoff">ImagePullBackOff</a> and <a href="/guides/pod-pending">pods stuck in Pending</a>.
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

export function ImagePullBackOff({ path }: { path: string }) {
  return (
    <Article path={path} title="ImagePullBackOff: why the image does not pull"
      lead="ImagePullBackOff means Kubernetes could not download a container image and is waiting before it tries again. The reason is in the pod’s events, usually in one line.">
      <section>
        <H id="message">Read the message first</H>
        <Code label="Terminal" code={`kubectl describe pod <pod> -n shop       # look for "Failed to pull image"
kubectl get events -n shop --field-selector involvedObject.name=<pod>`} />
        <p>
          <code>ErrImagePull</code> and <code>ImagePullBackOff</code> are the same problem at two moments. The first is a
          pull that just failed. The second is the wait before the next try, which grows to at most five minutes.
        </p>
      </section>
      <section>
        <H id="meanings">What the message means</H>
        <ul>
          <li><strong><code>manifest unknown</code> or <code>not found</code>:</strong> the registry has no such tag or repository. Look for a typo, or a build that never pushed its image.</li>
          <li><strong><code>unauthorized</code>, <code>denied</code> or <code>no basic auth credentials</code>:</strong> the registry wants a login. Many registries also answer this way when the repository does not exist, so check the name too.</li>
          <li><strong><code>toomanyrequests</code> or <code>429</code>:</strong> you reached the registry’s pull limit. Log in to it, or pull through a mirror.</li>
          <li><strong><code>no match for platform in manifest</code>:</strong> the image was not built for the node’s processor, for example an Arm image on an x86 node.</li>
          <li><strong><code>no such host</code>, <code>i/o timeout</code> or <code>x509</code>:</strong> the node cannot reach the registry, or does not trust its certificate. The image is fine. Look at DNS, the proxy, the firewall and the registry’s certificate.</li>
          <li><strong>The status is <code>InvalidImageName</code>:</strong> the image reference itself is malformed.</li>
        </ul>
        <p>Check the exact reference that the Deployment uses, and whether it exists:</p>
        <Code label="Terminal" code={String.raw`kubectl get deployment checkout -n shop -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{"  "}{.image}{"\n"}{end}'
docker manifest inspect <image>`} />
      </section>
      <section>
        <H id="credentials">If it needs credentials</H>
        <p>
          The pull secret must be in the same namespace as the pod, and the pod or its service account must name it. A
          secret in <code>default</code> does not help a pod in <code>shop</code>.
        </p>
        <Code label="Terminal" code={String.raw`kubectl get pod <pod> -n shop -o jsonpath='{.spec.imagePullSecrets}'
kubectl create secret docker-registry regcred -n shop \
  --docker-server=<registry> --docker-username=<user> --docker-password=<token>
kubectl patch serviceaccount default -n shop -p '{"imagePullSecrets":[{"name":"regcred"}]}'`} />
        <p>
          Use a read-only token rather than your own password, because the command stays in your shell history. Only pods
          created after the change use the secret. For the cloud’s own registry on EKS, GKE and AKS, the nodes usually log
          in with a cloud identity instead: check its permission to read the registry.
        </p>
      </section>
      <section>
        <H id="some-nodes">If it fails on some nodes only</H>
        <p>
          A node that already has the image can start the pod without the registry, unless the pull policy is{' '}
          <code>Always</code>. So a broken login or a deleted tag can stay hidden for weeks, until a pod lands on a new
          node. Treat it as broken everywhere. From Kubernetes 1.35 on, a node asks the registry again when a pod
          does not bring the secret the image was pulled with, so a missing login shows up sooner.
        </p>
      </section>
      <section>
        <H id="after">After the fix</H>
        <p>
          Kubernetes tries again on its own, but the wait can be several minutes. Deleting the stuck pod makes its
          Deployment create a new one at once. If this began with a deploy, the pods of the previous version are usually
          still serving, and <a href="/guides/kubernetes-rollback">a rollback</a> removes the stuck ones.
        </p>
        {SNIFFDOG}
      </section>
    </Article>
  );
}

export function PodPending({ path }: { path: string }) {
  return (
    <Article path={path} title="Pod stuck in Pending: how to find out why"
      lead="A pod stays Pending when Kubernetes has not found a node for it, or when the node is still preparing it. The scheduler writes down the reason for every node.">
      <section>
        <H id="message">Ask the scheduler</H>
        <Code label="Terminal" code={`kubectl describe pod <pod> -n shop       # read the last FailedScheduling event
kubectl get events -n shop --field-selector reason=FailedScheduling`} />
        <p>The message counts the nodes by the reason each one was refused. A node short of both CPU and memory is counted twice.</p>
        <Code label="Example" code={"0/5 nodes are available: 1 node(s) didn't match Pod's node affinity/selector,\n1 node(s) had untolerated taint(s), 3 Insufficient cpu."} />
        <p>
          You need one node that passes every check. Here three nodes would do if they had more CPU to give, so that is the
          problem to solve.
        </p>
      </section>
      <section>
        <H id="meanings">What each reason means</H>
        <ul>
          <li><strong><code>Insufficient cpu</code> or <code>Insufficient memory</code>:</strong> what is left on the node is smaller than the pod’s request.</li>
          <li><strong><code>untolerated taint</code>:</strong> the node is reserved, or has a problem such as disk pressure. Add a toleration only if the pod belongs there.</li>
          <li><strong><code>{"didn't match Pod's node affinity/selector"}</code>:</strong> no node has the label that the pod asks for. Compare it with <code>kubectl get nodes --show-labels</code>.</li>
          <li><strong><code>{"didn't match pod anti-affinity rules"}</code>:</strong> a rule keeps replicas apart, and there are more replicas than places to put them.</li>
          <li><strong><code>unbound immediate PersistentVolumeClaims</code>:</strong> the pod waits for a volume. See below.</li>
          <li><strong><code>were unschedulable</code>:</strong> the node is cordoned, often left over from maintenance. <code>kubectl uncordon</code> opens it again.</li>
          <li><strong><code>Too many pods</code>:</strong> the node is at its pod limit, whatever its CPU and memory.</li>
        </ul>
      </section>
      <section>
        <H id="requests">Insufficient CPU while the nodes look idle</H>
        <p>
          The scheduler counts requests, not use. A node at 10% CPU is full once the requests on it add up to what it can
          give out. Compare the two:
        </p>
        <Code label="Terminal" code={`kubectl describe node <node>       # "Allocated resources" is what is requested
kubectl top node                   # what is really used (needs metrics-server)`} />
        <p>
          If the requests are far above real use, lower them where you have measured the peak. If they are right, add a
          node. With a cluster autoscaler, look for a <code>NotTriggerScaleUp</code> event on the pod: it says why no node
          was added.
        </p>
      </section>
      <section>
        <H id="volumes">Waiting for a volume</H>
        <Code label="Terminal" code={`kubectl get pvc -n shop
kubectl describe pvc <claim> -n shop`} />
        <p>
          Common causes are a storage class that does not exist, no default storage class, or a volume in a zone where the
          pod may not run. A claim whose class uses <code>WaitForFirstConsumer</code> stays Pending until the pod has a node.
          That is normal, so look for another reason first.
        </p>
      </section>
      <section>
        <H id="other">No scheduling event?</H>
        <ul>
          <li><strong>The pod already has a node:</strong> see <code>kubectl get pod -o wide</code>. It is past the scheduler, and waits for an image, a volume or a Secret. <a href="/guides/imagepullbackoff">ImagePullBackOff</a> is the usual one.</li>
          <li><strong>There is no pod at all:</strong> look at the ReplicaSet with <code>kubectl describe rs</code>. A quota or an admission policy can refuse a pod before it exists.</li>
          <li><strong>Nothing is written anywhere:</strong> check that the scheduler runs, and that <code>schedulerName</code> in the pod is right.</li>
        </ul>
        {SNIFFDOG}
      </section>
    </Article>
  );
}

export function ReadinessProbe({ path }: { path: string }) {
  return (
    <Article path={path} title="Readiness probe failed: why a running pod gets no traffic"
      lead="A pod can be Running and still show 0/1 ready. Its readiness probe fails, so Services stop sending it traffic. Kubernetes does not restart it for that.">
      <section>
        <H id="message">Read what the probe got</H>
        <Code label="Terminal" code={String.raw`kubectl describe pod <pod> -n shop       # "Readiness probe failed: ..." under Events
kubectl get pod <pod> -n shop -o jsonpath='{.spec.containers[*].readinessProbe}'`} />
        <ul>
          <li><strong><code>connection refused</code>:</strong> nothing listens on that port. The app is still starting, uses another port, or listens on <code>127.0.0.1</code> only.</li>
          <li><strong><code>statuscode: 404</code>:</strong> the app answers, but not on that path.</li>
          <li><strong><code>statuscode: 401</code> or <code>403</code>:</strong> the health path asks for a login.</li>
          <li><strong><code>statuscode: 500</code> or <code>503</code>:</strong> the app says it is not ready. Its own logs say why, often a dependency that it cannot reach.</li>
          <li><strong><code>context deadline exceeded</code> or <code>Client.Timeout</code>:</strong> the answer took longer than <code>timeoutSeconds</code>, which is 1 second unless you set it.</li>
        </ul>
        <p>
          Any status from 200 to 399 counts as ready. Unless you change it, a pod is taken out of service after three failed
          probes in a row, ten seconds apart.
        </p>
      </section>
      <section>
        <H id="try">Try it yourself</H>
        <Code label="Terminal" code={`kubectl port-forward pod/<pod> 8080:8080 -n shop
curl -i http://localhost:8080/ready`} />
        <p>
          If this works while the probe gets <code>connection refused</code>, the app probably listens on{' '}
          <code>127.0.0.1</code> only. A port-forward reaches that address, but the probe calls the pod’s own IP. Make the
          app listen on <code>0.0.0.0</code>.
        </p>
      </section>
      <section>
        <H id="now-and-then">If it fails now and then</H>
        <ul>
          <li><strong>The health check is slow under load.</strong> Look at CPU throttling and at the check’s own response time before you raise <code>timeoutSeconds</code>.</li>
          <li><strong>The check calls a shared dependency.</strong> When the database is slow, every pod becomes unready at the same moment, and a slow service turns into an outage. Check only what this pod needs to answer a request.</li>
          <li><strong>The app starts slowly.</strong> Use a <code>startupProbe</code>, so that the other probes wait until it is up.</li>
        </ul>
      </section>
      <section>
        <H id="traffic">See who gets traffic</H>
        <Code label="Terminal" code={`kubectl get endpointslices -n shop -l kubernetes.io/service-name=checkout
kubectl rollout status deployment/checkout -n shop`} />
        <p>
          A Service with no ready pod has nowhere to send its callers. With the default rollout strategy, a new version that
          never becomes ready stops the rollout while most of the old pods keep serving, so <a href="/guides/kubernetes-rollback">roll back</a> if you need time.
          If the pods restart as well, the liveness probe or the app itself is the cause: see{' '}
          <a href="/guides/crashloopbackoff">CrashLoopBackOff</a>.
        </p>
        {SNIFFDOG}
      </section>
    </Article>
  );
}
