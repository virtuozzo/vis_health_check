## Quick Start

The tool should be executed on the primary management node of a Virtuozzo Infrastructure cluster as the root user.

### Standard deployment

For a cluster with the Compute module enabled, ensure that the following files are available:

- `/etc/kolla/admin-openrc.sh` — authentication credentials.
- `/etc/kolla/id_rsa` — SSH private key used to access cluster nodes.

If file `/etc/kolla/admin-openrc.sh` is missing, create it:

```
su - vstoradmin -c 'kolla-ansible post-deploy'
```
Clone the repository:

```bash
git clone https://github.com/virtuozzo/vis_health_check.git
cd vis_health_check
```

Execute the health check:

```bash
python3 main.py
```

By default, the tool executes all applicable health checks and collects diagnostic information in the `exports` directory.

### Deployment without Compute

For clusters without the Compute module, use the `--nocompute` option and specify the appropriate credentials file and SSH private key:

```bash
python3 main.py --nocompute \
    --openrc /path/to/openrc \
    --ssh-key /path/to/ssh_private_key
```
- Public ssh key can be imported in admin panel> Settings> System settings> SSH keys
- For such deployments, the credentials file must contain at least the following variables:

```bash
export OS_USERNAME="admin"
export OS_PASSWORD="<password>"
```

### Additional Options

List available checks:

```bash
python3 main.py --list
```

List available exports:

```bash
python3 main.py --listexports
```

Execute a specific check without collecting exports:

```bash
python3 main.py --check TimeSyncCheck --noexports
```

Debugging: Enable detailed logging to check.log:

```bash
python3 main.py --debug
```

### Providing Results for Review

When submitting health check results for further investigation, provide:

- Health check console output.
- The `check.log` file.
- The contents of the `exports` directory.

Review the collected information before sharing it externally, as it may contain infrastructure configuration, internal IP addresses, hostnames, hardware identifiers, and other environment-specific information.
