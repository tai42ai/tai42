"""The names of the deployment's own principal and of what the platform writes as its own act."""

from tai42_contract.access_control.models import PrincipalKind

# The deployment's own principal, in both modes: the one principal with access control off; with it on, a
# principal row the platform seeds at boot.
DEPLOYMENT_PRINCIPAL = "deployment"
DEPLOYMENT_KIND: PrincipalKind = "deployment"

# Every id the platform itself writes into a field that otherwise holds a principal's or a key's id lies in this
# namespace, and no principal or key id does.
PLATFORM_PROVENANCE_PREFIX = "system:"

# The creator the platform writes on the deployment's own principal row.
DEPLOYMENT_CREATED_BY = f"{PLATFORM_PROVENANCE_PREFIX}boot"
