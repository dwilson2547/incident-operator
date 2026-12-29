---
name: csi-stale-mount
description: >-
  A CSI volume's mount on a node went stale: kubelet's volume-stats calls fail there, and new pods on that node can't
  start with the volume. The node mounts it afresh only once no pod there uses it.
match: {alertname: CSIVolumeStatsFailing, owner_kind: Deployment}
priority: 100
target: {kind: Deployment, name: owner_name, namespace: namespace}
precursors: [csi-stats-failures-node, csi-volume-users-node, deployment-strategy]
operations: [csi-stats-failures-6h, deployment-pods, deployment-status, namespace-failed-events, node-failedmount-events, {restart-stale-volume-workload: {autonomy: approve}}]
sourceDocs:
  - private container repo: web-workflows/docs/issues/2026_12_05_tower_share_stale_mount_blocks_worker_rollout.md
---

## What this looks like
The alert names a node, a CSI driver, and one Deployment on that node that mounts a volume (PVC) of that driver.
kubelet asks the driver for the volume's usage once a minute per pod; with a stale mount each call fails ("stale file
handle"). Pods already running may still read the volume. A new pod on that node gets the same stale mount and fails
with CreateContainerError "stale NFS file handle" or "failed to prepare subPath", even on SMB volumes.
The node holds one shared mount per volume and unmounts it only when no pod there uses it; the next pod then mounts
it afresh. Restarting the CSI node plugin does not help: mounts outlive it.

## Investigation
- csi-stats-failures-node is now: failed_5m above 0 means still failing; 0 means it has cleared.
  other_nodes_failing_5m listing other nodes means the share itself changed on the server; each node still needs its
  own workloads rolled. csi-stats-failures-6h shows when it started.
- csi-volume-users-node: usage_missing 1 means kubelet can't read this volume's usage while this Deployment's pods
  use it on the node: this volume is the stale one. usage_missing 0 means it reads fine, or the Deployment has no pod
  there any more. other_users 1 or more means other workloads on the node hold the same volume.
- deployment-strategy: Recreate stops the old pods before the new one starts; RollingUpdate starts the new pod first.
- namespace-failed-events, deployment-pods: a pod stuck in CreateContainerError on the node confirms it.

## Remediation
- restart-stale-volume-workload can restart only private/web-workflows-worker and
  gpu-scheduler/gpu-scheduler-transcode. Propose it for one of those only when all four hold: failed_5m above 0, usage_missing 1, other_users 0, and spec.strategy.type is Recreate.
  Its pods leave the node first, so the node mounts the volume afresh.
- If any of the four doesn't hold, the operation is none:
  - failed_5m 0: the mount has recovered or was already rolled; nothing to do.
  - usage_missing 0: this volume isn't stale here; if failed_5m is above 0, another volume of the driver is.
  - spec.strategy.type RollingUpdate: a restart starts the new pod beside the old one, on the same stale mount.
    Escalate "change the Deployment's update strategy in its chart so old pods stop before new ones start, or cordon
    the node, delete its pods that mount the volume, and uncordon once they run elsewhere".
  - other_users 1 or more: escalate "every workload on the node that mounts the volume must leave it at once".
  - Any other Deployment that meets the four: escalate "kubectl -n <namespace> rollout restart deployment/<name>".
- Never suggest restarting the CSI node plugin pod: mounts outlive it.
