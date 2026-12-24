# Vanpi lifecycle policy TODO

[Pi documentation index](../../README.md)

- [ ] Put lifecycle reconciliation from the ignition hooks behind the
  `vanpi-policy.service` oneshot. Keep policy decisions in an idempotent script;
  use systemd for execution, serialization, status, and logging. The hooks still
  invoke the policy script (`internet_switches.sh`) directly.

- [ ] Change the ignition hooks to update ignition state and dispatch
  `vanpi-policy.service` asynchronously. Ignition detection is already
  event-driven through `ignitionmon.service`; this change should prevent the
  monitor from blocking while disk and network actions complete.
