#!/usr/bin/python3
import os
import re
import sys
import subprocess
import argparse
from pathlib import Path
from dotenv import load_dotenv
import shutil
import time
import datetime  
import yaml
import git

def check_helm_installation():
    """Check if Helm is installed, install if not"""
    if shutil.which('helm') is None:
        print("Helm not found. Installing Helm...")
        cmd = "curl https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3 | bash"
        if not execute_command(cmd):
            print("Failed to install Helm")
            sys.exit(1)
        print("Helm installed successfully")
    else:
        print("Helm is already installed")

def strip_inline_comment(value):
    """Remove a trailing '# comment' from a .env value.

    As in dotenv, '#' starts a comment only outside quotes and after a space,
    so values such as 'pass#word' or '"a # b"' are kept as they are.
    """
    quote = None
    for i, char in enumerate(value):
        if quote:
            if char == quote:
                quote = None
        elif char in ('"', "'"):
            quote = char
        elif char == '#' and (i == 0 or value[i - 1].isspace()):
            return value[:i].rstrip()
    return value.rstrip()

def load_environment():
    """Load environment variables from .env file and process computed variables"""
    if not os.path.exists('.env'):
        print("Error: .env file not found")
        print("Please copy .env.example to .env and set your values")
        sys.exit(1)
    
    env_vars = {}
    computed_vars = {}
    
    # First pass to collect variable definitions
    with open('.env', 'r') as file:
        for line in file:
            line = line.strip()
            if line and not line.startswith('#'):
                key, value = line.split('=', 1)
                key = key.strip()
                value = strip_inline_comment(value.strip())
                
                # Check if value contains an expression with '+'
                if '+' in value:
                    computed_vars[key] = value
                else:
                    env_vars[key] = value
    
    # Now process the computed variables
    for key, expression in computed_vars.items():
        # Split expression into its component parts
        parts = [p.strip() for p in expression.split('+')]
        
        # Process each part
        processed_parts = []
        for part in parts:
            # Check if part is a literal string (in quotes)
            if (part.startswith("'") and part.endswith("'")) or \
               (part.startswith('"') and part.endswith('"')):
                processed_parts.append(part.strip("'\""))
            # Check if part references another variable
            else:
                var_name = part.strip()
                if var_name in env_vars:
                    processed_parts.append(env_vars[var_name])
                else:
                    print(f"Warning: Variable {var_name} referenced in {key} not found")
                    processed_parts.append("")
        
        # Combine all parts into final value
        env_vars[key] = ''.join(processed_parts)

    # Regex-safe copy of BASE_DOMAIN, used by the Varnish rate limit
    if env_vars.get('BASE_DOMAIN'):
        env_vars['BASE_DOMAIN_REGEX'] = re.escape(env_vars['BASE_DOMAIN'].strip('"\''))
    
    return env_vars

COMPONENTS_FILE = Path('components.yaml')
CORE_MANIFESTS_DIR = Path('manifests/core')

def load_component_definitions():
    """Read the optional components from components.yaml"""
    with open(COMPONENTS_FILE, 'r') as f:
        return yaml.safe_load(f)['components']

def parse_component_list(value):
    """Turn an OPTIONAL_COMPONENTS value such as 'a, b  # comment' into ['a', 'b']"""
    value = value.split('#', 1)[0].strip().strip('"\'')
    return [name.strip() for name in value.split(',') if name.strip()]

def check_components(env_vars):
    """Return the enabled components and every problem found in their configuration"""
    definitions = load_component_definitions()
    enabled = parse_component_list(env_vars.get('OPTIONAL_COMPONENTS', ''))
    errors = []
    for name in enabled:
        if name not in definitions:
            errors.append(f"Unknown component '{name}' (known: {', '.join(definitions)})")
            continue
        for required in definitions[name].get('requires', []):
            if required not in enabled:
                errors.append(f"Component '{name}' requires '{required}' to be enabled too")
        for var in definitions[name].get('env', []):
            if not env_vars.get(var, '').strip().strip('"\''):
                errors.append(f"Component '{name}' needs a value for {var} in .env")
    return enabled, errors

def enabled_components(env_vars):
    """Return the enabled components, or stop if their configuration is not valid"""
    enabled, errors = check_components(env_vars)
    if errors:
        print("Error: OPTIONAL_COMPONENTS in .env is not valid:")
        for error in errors:
            print(f"  - {error}")
        sys.exit(1)
    return enabled

def component_of(file_path):
    """Return the component that owns a manifest, or None for core and other files"""
    resolved = Path(file_path).resolve()
    for name, definition in load_component_definitions().items():
        if Path(definition['path']).resolve() in resolved.parents:
            return name
    return None

def enabled_manifests(components):
    """Core manifests plus those of the enabled components, sorted by file name"""
    definitions = load_component_definitions()
    folders = [CORE_MANIFESTS_DIR] + [Path(definitions[name]['path']) for name in components]
    files = [f for folder in folders for f in folder.glob('*.yaml')]
    seen = {}
    for f in files:
        if f.name in seen:
            print(f"Error: {f} and {seen[f.name]} have the same file name")
            sys.exit(1)
        seen[f.name] = f
    # Sorting by file name (not by folder) keeps the numeric deployment order
    return sorted(files, key=lambda f: f.name)

def apply_conditionals(content, components, source):
    """Keep or drop the lines between '#@if [not] <component>' and '#@endif'"""
    known = load_component_definitions()
    output, stack = [], []

    def fail(line_number, message):
        print(f"Error: {source}:{line_number}: {message}")
        sys.exit(1)

    for line_number, line in enumerate(content.splitlines(keepends=True), 1):
        marker = line.strip()
        if marker.startswith('#@if '):
            words = marker[len('#@if '):].split()
            negate = words[:1] == ['not']
            if negate:
                words = words[1:]
            if len(words) != 1 or words[0] not in known:
                fail(line_number, f"'{marker}' must name one component of {COMPONENTS_FILE}")
            stack.append((words[0] in components) != negate)
        elif marker == '#@endif':
            if not stack:
                fail(line_number, "'#@endif' without '#@if'")
            stack.pop()
        elif marker.startswith('#@'):
            fail(line_number, f"unknown marker '{marker}'")
        elif all(stack):
            output.append(line)
    if stack:
        fail(line_number, "'#@if' without '#@endif'")
    return ''.join(output)

def process_yaml(file_path, env_vars, components=None):
    """Resolve the #@if blocks, then replace placeholders with environment variables"""
    with open(file_path, 'r') as f:
        content = f.read()

    if components is None:
        components = enabled_components(env_vars)
    content = apply_conditionals(content, components, file_path)

    # Without BASE_DOMAIN the Varnish rate limit would silently match no host
    if '${BASE_DOMAIN_REGEX}' in content and 'BASE_DOMAIN_REGEX' not in env_vars:
        print(f"Error: {file_path} needs BASE_DOMAIN in .env (for example BASE_DOMAIN=opencitations.net)")
        sys.exit(1)

    for key, value in env_vars.items():
        # Rimuovi apici solo all'inizio e alla fine della stringa
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1]
        content = content.replace(f"${{{key}}}", value)
    return content

def execute_command(command, env=None, quiet=False):
    """Execute a shell command and capture its output"""
    try:
        result = subprocess.run(command, 
                              shell=True, 
                              check=True, 
                              capture_output=True, 
                              text=True,
                              env=env)  # Added env parameter
        if result.stdout and not quiet:
            print(result.stdout)
    except subprocess.CalledProcessError as e:
        if not quiet:
            print(f"Error executing command: {command}")
            print(e.stderr)
        return False
    return True

def confirm(prompt="Are you sure? [y/N]"):
    """Ask for user confirmation"""
    response = input(prompt).strip().lower()
    return response in ['y', 'yes']

def create_secrets(env_vars):
    """Create secrets from 00-secrets.yaml"""
    print("\n1. Creating secrets...")
    if not confirm("Do you want to create secrets? [y/N] "):
        print("Skipping secrets creation.")
        return

    secrets_path = "./preliminary/00-secrets.yaml"
    processed_secrets = process_yaml(secrets_path, env_vars)
    tmp_secrets_file = Path(f"/tmp/00-secrets.yaml")
    tmp_secrets_file.write_text(processed_secrets)

    if not execute_command(f"kubectl apply -f {tmp_secrets_file}"):
        print(f"Failed to apply {secrets_path}")
        sys.exit(1)
    tmp_secrets_file.unlink()
    print("Secrets created successfully.")

def install_metallb(env_vars):
    """Check and install MetalLB if not already installed"""
    print("\n2. Installing MetalLB...")
    if not confirm("Do you want to install MetalLB? [y/N] "):
        print("Skipping MetalLB installation.")
        return

    result = subprocess.run(
        "kubectl get namespace metallb-system",
        shell=True, capture_output=True, text=True
    )

    if result.returncode == 0:  # MetalLB is already installed
        print("MetalLB is already installed. Skipping installation.")
    else:
        print("MetalLB not found. Installing MetalLB...")
        if not execute_command("kubectl apply -f https://raw.githubusercontent.com/metallb/metallb/v0.13.7/config/manifests/metallb-native.yaml"):
            print("Failed to install MetalLB.")
            sys.exit(1)

    print("Waiting for MetalLB pods to be ready...")
    ready = False
    for _ in range(10):  # Check readiness for up to 5 minutes
        time.sleep(30)
        pods = subprocess.run(
            "kubectl get pods -n metallb-system -o jsonpath='{.items[*].status.containerStatuses[*].ready}'",
            shell=True, capture_output=True, text=True
        )
        if "false" not in pods.stdout and "true" in pods.stdout:
            ready = True
            break
    if not ready:
        print("MetalLB pods are not ready. Please check the logs.")
        sys.exit(1)

    print("\nConfiguring MetalLB with 01-metallb-config.yaml...")
    metallb_config_path = "./preliminary/01-metallb-config.yaml"
    processed_content = process_yaml(metallb_config_path, env_vars)
    tmp_file = Path(f"/tmp/01-metallb-config.yaml")
    tmp_file.write_text(processed_content)

    if not execute_command(f"kubectl apply -f {tmp_file}"):
        print(f"Failed to apply {metallb_config_path}")
        sys.exit(1)
    tmp_file.unlink()

    print("MetalLB installed and configured successfully.")


def configure_storage(env_vars):
    """Configure storage from 02-storage.yaml"""
    print("\n3. Configuring storage...")
    if not confirm("Do you want to configure storage? [y/N] "):
        print("Skipping storage configuration.")
        return

    storage_path = "./preliminary/02-storage.yaml"
    processed_storage = process_yaml(storage_path, env_vars)
    tmp_storage_file = Path(f"/tmp/02-storage.yaml")
    tmp_storage_file.write_text(processed_storage)

    if not execute_command(f"kubectl apply -f {tmp_storage_file}"):
        print(f"Failed to apply {storage_path}")
        sys.exit(1)
    tmp_storage_file.unlink()
    print("Storage configured successfully.")

def install_traefik(env_vars):
    """Check and install/update Traefik in the cluster"""
    print("\n4. Installing Traefik...")
    if not confirm("Do you want to install/update Traefik? [y/N] "):
        print("Skipping Traefik installation/update.")
        return

    # Pin the chart: without --version Helm takes the newest chart, which can
    # bring breaking changes (CRDs to upgrade first, renamed values)
    chart_version = env_vars.get('TRAEFIK_CHART_VERSION', '').strip('"\'')
    if not chart_version:
        print("Error: set TRAEFIK_CHART_VERSION in .env (the Traefik Helm chart version to install)")
        print("The version running now is in the CHART column of: helm list -n default")
        sys.exit(1)
    print(f"Traefik Helm chart version: {chart_version}")

    # Get user's home directory
    home_dir = os.path.expanduser("~")
    
    # Set up Helm environment variables
    helm_env = os.environ.copy()
    helm_env.update({
        'HELM_REPOSITORY_CONFIG': os.path.join(home_dir, '.config/helm/repositories.yaml'),
        'HELM_REPOSITORY_CACHE': os.path.join(home_dir, '.cache/helm/repository'),
        'HELM_CONFIG_HOME': os.path.join(home_dir, '.config/helm')
    })

    # Process the Traefik values file for variables
    values_file_path = "./preliminary/03-traefik-values.yaml"
    print(f"Processing {values_file_path} for variable substitution...")
    
    # Create a temporary file with processed values
    processed_values = process_yaml(values_file_path, env_vars)
    tmp_values_file = Path("/tmp/03-traefik-values.yaml")
    tmp_values_file.write_text(processed_values)

    # First, verify if Traefik repository exists
    print("Checking Traefik Helm repository status...")
    repo_check = subprocess.run(
        "helm repo list | grep traefik",
        shell=True, capture_output=True, text=True,
        env=helm_env
    )
    
    # Add repository if not found
    if repo_check.returncode != 0:
        print("Adding Traefik Helm repository...")
        if not execute_command("helm repo add traefik https://traefik.github.io/charts", env=helm_env, quiet=False):
            print("Failed to add Traefik Helm repository.")
            sys.exit(1)
    
    # Update all Helm repositories to get the latest versions
    print("Updating Helm repositories...")
    if not execute_command("helm repo update", env=helm_env, quiet=False):
        print("Failed to update Helm repositories.")
        sys.exit(1)

    # Check if Traefik is already installed
    result = subprocess.run(
        "kubectl get deployment traefik --namespace default",
        shell=True, capture_output=True, text=True,
        env=helm_env
    )

    try:
        if result.returncode != 0:  # Traefik not found
            print("Traefik not found in the cluster. Installing Traefik...")
            
            # Install Traefik using Helm with processed values file
            install_command = (
                f"helm install --values={tmp_values_file} traefik traefik/traefik "
                f"--namespace default --version {chart_version}"
            )
            if not execute_command(install_command, env=helm_env, quiet=False):
                print("Failed to install Traefik.")
                sys.exit(1)

            print("Traefik installed successfully.")
            apply_traefik_middlewares(env_vars)
        else:
            print("Traefik is already installed in the cluster.")
            if confirm("Do you want to update Traefik's configuration? [y/N] "):
                # The new configuration may reference these middlewares: they must exist first
                apply_traefik_middlewares(env_vars)
                print("Updating Traefik configuration...")
                
                # Update Traefik using Helm upgrade with processed values file
                upgrade_command = (
                    f"helm upgrade --values={tmp_values_file} traefik traefik/traefik "
                    f"--namespace default --version {chart_version}"
                )
                if not execute_command(upgrade_command, env=helm_env, quiet=False):
                    print("Failed to update Traefik configuration.")
                    sys.exit(1)
                    
                print("Traefik configuration updated successfully.")
            else:
                print("Skipping Traefik configuration update.")
    finally:
        # Clean up the temporary file
        if tmp_values_file.exists():
            tmp_values_file.unlink()

def apply_traefik_middlewares(env_vars):
    """Apply the middlewares referenced by Traefik's static configuration.

    If an entrypoint middleware is missing, every route on that entrypoint
    answers 404, so this runs before a Traefik upgrade and right after a fresh
    install (the Middleware CRD only exists once Traefik is installed).
    """
    middlewares_path = "./preliminary/05-traefik-middlewares.yaml"
    processed_middlewares = process_yaml(middlewares_path, env_vars)
    tmp_middlewares_file = Path("/tmp/05-traefik-middlewares.yaml")
    tmp_middlewares_file.write_text(processed_middlewares)
    try:
        if not execute_command(f"kubectl apply -f {tmp_middlewares_file}"):
            print(f"Failed to apply {middlewares_path}")
            sys.exit(1)
    finally:
        tmp_middlewares_file.unlink()
    print("Traefik middlewares applied successfully.")

def configure_dashboard(env_vars):
    """Configure the Traefik dashboard"""
    print("\n5. Configuring Traefik dashboard...")
    if not confirm("Do you want to configure the Traefik dashboard? [y/N] "):
        print("Skipping Traefik dashboard configuration.")
        return

    dashboard_path = "./preliminary/04-traefik-dashboard.yaml"
    processed_dashboard = process_yaml(dashboard_path, env_vars)
    tmp_dashboard_file = Path(f"/tmp/04-traefik-dashboard.yaml")
    tmp_dashboard_file.write_text(processed_dashboard)

    if not execute_command(f"kubectl apply -f {tmp_dashboard_file}"):
        print(f"Failed to apply {dashboard_path}")
        sys.exit(1)
    tmp_dashboard_file.unlink()
    print("Traefik dashboard configured successfully.")

def init_infrastructure():
    """Initialize the base infrastructure"""
    print("You are about to initialize the base infrastructure:")
    print("------------------------------------------------")
    print("0. Check Helm installation")
    print("1. Create secrets (preliminary/00-secrets.yaml)")
    print("2. Install MetalLB (preliminary/01-metallb-config.yaml)")
    print("3. Configure storage (preliminary/02-storage.yaml)")
    print("4. Install Traefik (preliminary/03-traefik-values.yaml + 05-traefik-middlewares.yaml)")
    print("5. Configure Traefik dashboard (preliminary/04-traefik-dashboard.yaml)")
    print("------------------------------------------------")

    # Check Helm installation
    print("\nStep 0: Checking Helm installation...")
    check_helm_installation()
    
    
    env_vars = load_environment()

    print("\nEnvironment variables:")
    for key, value in sorted(env_vars.items()):
        if not key.startswith('_'):
            print(f"{key}={value}")

    create_secrets(env_vars)
    install_metallb(env_vars)
    configure_storage(env_vars)
    install_traefik(env_vars)
    configure_dashboard(env_vars)

    print("Infrastructure initialization completed.")

def deploy_manifest(manifest_path):
    """Deploy a specific manifest file"""
    if not os.path.exists(manifest_path):
        print(f"Error: File {manifest_path} not found")
        return False

    env_vars = load_environment()
    components = enabled_components(env_vars)
    owner = component_of(manifest_path)
    if owner and owner not in components:
        print(f"Error: {manifest_path} belongs to the component '{owner}', which is not enabled in .env")
        print("Enable it with: python3.11 ./deploy.py --components")
        return False

    print(f"Applying {manifest_path}...")

    processed_content = process_yaml(manifest_path, env_vars, components)
    tmp_file = Path(f"/tmp/{Path(manifest_path).name}")
    tmp_file.write_text(processed_content)

    success = execute_command(f"kubectl apply -f {tmp_file}")
    tmp_file.unlink()
    
    return success

def print_components(components):
    """Show which optional components are enabled and which are not"""
    definitions = load_component_definitions()
    print("Optional components:")
    for name, definition in definitions.items():
        state = "enabled " if name in components else "disabled"
        print(f"  [{state}] {name}: {definition['description']}")

def deploy_all_manifests():
    """Deploy the core manifests and those of the enabled components"""
    if not CORE_MANIFESTS_DIR.exists():
        print(f"Error: {CORE_MANIFESTS_DIR} directory not found")
        return False

    env_vars = load_environment()
    components = enabled_components(env_vars)
    print_components(components)

    print("\nYou are about to deploy the following manifests:")
    manifests = enabled_manifests(components)
    for manifest in manifests:
        print(f"- {manifest}")

    print("\nEnvironment variables:")
    for key, value in sorted(env_vars.items()):
        if not key.startswith('_'):
            print(f"{key}={value}")

    if not confirm("Do you want to proceed with deploying ALL manifests? [y/N] "):
        print("Deployment cancelled.")
        return False

    for manifest in manifests:
        if not deploy_manifest(manifest):
            return False
    return True

def preview_file(file_path):
    """
    Preview how a file will look after variable substitution.
    This function loads environment variables and shows how the file would look
    with all variables replaced, without actually applying it.
    
    Args:
        file_path (str): Path to the YAML file to preview
    """
    try:
        # First verify the file exists
        if not os.path.exists(file_path):
            print(f"Error: File {file_path} not found")
            sys.exit(1)
            
        # Load environment variables
        print(f"Loading environment variables...")
        env_vars = load_environment()
        
        components = enabled_components(env_vars)
        owner = component_of(file_path)
        if owner and owner not in components:
            print(f"Note: the component '{owner}' is not enabled in .env, so this file is not deployed")

        # Process the file
        print(f"\nPreviewing {file_path} with variable substitution:")
        print("=" * 80)  # Visual separator for better readability

        # Process the YAML file
        processed_content = process_yaml(file_path, env_vars, components)
        
        # Print the processed content
        print(processed_content)
        print("=" * 80)  # Visual separator at the end
        
        # Print which variables were replaced
        # This helps users understand what substitutions were made
        original_content = Path(file_path).read_text()
        replacements = []
        
        for key, value in env_vars.items():
            placeholder = f"${{{key}}}"
            if placeholder in original_content:
                replacements.append((key, value))
        
        if replacements:
            print("\nVariable substitutions made:")
            for key, value in replacements:
                print(f"  ${{{key}}} → {value}")
        else:
            print("\nNo variable substitutions were needed in this file.")
            
    except Exception as e:
        print(f"Error while previewing file: {str(e)}")
        sys.exit(1)

def create_production_files(output_dir="production-ready"):
    """
    Creates production-ready versions of all manifest files with variables substituted.
    This function processes all YAML files in the manifests directory and creates
    corresponding versions with all variables replaced from the environment file.
    
    Args:
        output_dir (str): Directory where production files will be created
        
    The function will:
    1. Create the output directory if it doesn't exist
    2. Clean any existing YAML files in that directory
    3. Process each manifest file, replacing variables
    4. Create a detailed summary including variable substitutions
    """
    try:
        print("\nStarting Fleet Production Process...")
        print("====================================")
        
        # First, load environment variables
        print("1. Loading environment variables...")
        env_vars = load_environment()
        
        # Create output directory if it doesn't exist
        output_path = Path(output_dir)
        output_path.mkdir(exist_ok=True)
        print(f"2. Ensuring output directory exists: {output_dir}/")
        
        # Clean existing files in the output directory
        print(f"3. Cleaning existing files in {output_dir}/...")
        file_count = 0
        for existing_file in output_path.glob("*.yaml"):
            existing_file.unlink()
            file_count += 1
        if file_count > 0:
            print(f"   Cleaned {file_count} existing files")
            
        # Get the core manifests and those of the enabled components
        if not CORE_MANIFESTS_DIR.exists():
            print(f"Error: {CORE_MANIFESTS_DIR} directory not found")
            sys.exit(1)

        components = enabled_components(env_vars)
        print_components(components)
        manifest_files = enabled_manifests(components)
        if not manifest_files:
            print("Error: No manifest files found")
            sys.exit(1)
            
        print(f"\n4. Found {len(manifest_files)} manifest files to process...")
        
        # Keep track of which variables are used in which files
        file_var_usage = {}
        
        # Process each manifest file
        processed_count = 0
        for source_file in manifest_files:
            try:
                print(f"\nProcessing {source_file.name}...")
                
                # Create corresponding output file path
                output_file = output_path / source_file.name
                
                # Read original content to track variable usage
                original_content = source_file.read_text()
                used_vars = []
                for key in env_vars:
                    if f"${{{key}}}" in original_content:
                        used_vars.append(key)
                file_var_usage[source_file.name] = used_vars
                
                # Process the YAML file
                processed_content = process_yaml(str(source_file), env_vars, components)
                
                # Write the processed content to the output file
                output_file.write_text(processed_content)
                
                # Verify the written file is valid YAML
                try:
                    # Use load_all to support multiple YAML documents in one file
                    list(yaml.safe_load_all(processed_content))
                    print(f"✓ Successfully created: {output_file}")
                    processed_count += 1
                except yaml.YAMLError as e:
                    print(f"⚠ Error: Generated file {output_file.name} contains invalid YAML:")
                    print(str(e))
                    # Remove the invalid file
                    output_file.unlink()
                
            except Exception as e:
                print(f"✗ Error processing {source_file.name}: {str(e)}")
                continue
        
        # Create a summary file
        print("\n5. Generating fleet summary...")
        summary_file = output_path / "FLEET_SUMMARY.md"
        summary_content = [
            "# Fleet Deployment Summary",
            "",
            f"Generated on: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "",
            "## Processed Files:",
            ""
        ]
        
        # Add information about each processed file
        for source_file in manifest_files:
            output_file = output_path / source_file.name
            if output_file.exists():
                file_size = output_file.stat().st_size
                summary_content.append(f"- {source_file.name} ({file_size:,} bytes)")
                # Add variables used in this file
                if file_var_usage[source_file.name]:
                    summary_content.append("  Variables used in this file:")
                    for var in sorted(file_var_usage[source_file.name]):
                        summary_content.append(f"    - ${{{var}}} → {env_vars[var]}")
                else:
                    summary_content.append("  No variables used in this file")
                summary_content.append("")  # Add blank line between files
        
        # Get all used variables across all files
        all_used_vars = set()
        for vars_used in file_var_usage.values():
            all_used_vars.update(vars_used)
        
        # Add section for variable substitutions
        summary_content.extend([
            "## Environment Variable Substitutions:",
            "",
            "### Variables Used:",
            ""
        ])
        
        # Document which variables were used and their values
        for key in sorted(all_used_vars):
            if not key.startswith('_'):  # Skip internal variables
                summary_content.append(f"- ${{{key}}} → {env_vars[key]}")
        
        # Add section for unused variables
        unused_vars = set(env_vars.keys()) - all_used_vars
        if unused_vars:
            summary_content.extend([
                "",
                "### Unused Variables:",
                "The following variables were available but not used in any file:",
                ""
            ])
            for key in sorted(unused_vars):
                if not key.startswith('_'):  # Skip internal variables
                    summary_content.append(f"- ${{{key}}} → {env_vars[key]}")
        
        # Write the summary file
        summary_file.write_text('\n'.join(summary_content))
        
        print(f"""
Fleet creation complete!
======================
- Processed {processed_count} out of {len(manifest_files)} files
- Files are available in: {output_dir}/
- Summary file created: {output_dir}/FLEET_SUMMARY.md
""")
        
    except Exception as e:
        print(f"\nError creating production files: {str(e)}")
        sys.exit(1)

def resource_ids(contents):
    """Return (kind, namespace, name) of every Kubernetes resource in some YAML texts"""
    ids = set()
    for content in contents:
        try:
            documents = list(yaml.safe_load_all(content))
        except yaml.YAMLError:
            continue
        for doc in documents:
            if isinstance(doc, dict) and doc.get('kind') and isinstance(doc.get('metadata'), dict):
                metadata = doc['metadata']
                ids.add((doc['kind'], metadata.get('namespace', 'default'), metadata.get('name', '?')))
    return ids

def show_changes(original_files, new_files):
    """
    Shows the differences between the original and new files.
    Highlights additions, modifications, and removals.
    """
    changes = {
        'add': [],      # File nuovi
        'modify': [],   # File modificati
        'remove': []    # File rimossi
    }
    
    # Check for new and modified files
    for new_file in new_files:
        if new_file not in original_files:
            changes['add'].append(new_file)
        elif original_files[new_file] != new_files[new_file]:
            changes['modify'].append(new_file)
    
    # Check for removed files
    for old_file in original_files:
        if old_file not in new_files:
            changes['remove'].append(old_file)
            
    # Display changes summary
    print("\nChanges to be applied:")
    print("=====================")
    
    if not any(changes.values()):
        print("\nNo changes detected. Your files are up to date!")
        return False
        
    if changes['add']:
        print("\n  \033[32m+ Add\033[0m:")
        for file in changes['add']:
            print(f"    + {file}")
            
    if changes['modify']:
        print("\n  \033[33m~ Modify\033[0m:")
        for file in changes['modify']:
            print(f"    ~ {file}")
            
    if changes['remove']:
        print("\n  \033[31m- Remove\033[0m:")
        for file in changes['remove']:
            print(f"    - {file}")
            
    return True

def create_production_files_and_push(output_dir="production-ready"):
    """
    Creates production files and pushes them to a private repository on the `main` branch,
    showing a change plan first.
    It also handles the removal of files that are no longer present in the local manifests.
    """
    repo_path = Path("/tmp/private-repo")
    
    try:
        print("\nInitializing Fleet Production Process...")
        print("=====================================")

        # Load environment variables
        print("\n1. Loading environment variables...")
        env_vars = load_environment()
        
        # Verify git credentials
        private_repo_url = env_vars.get("PRIVATE_REPO_URL")
        git_username = env_vars.get("GIT_USERNAME")
        git_token = env_vars.get("GIT_TOKEN")

        if not all([private_repo_url, git_username, git_token]):
            print("Error: Missing git credentials in .env file.")
            print("Required variables: PRIVATE_REPO_URL, GIT_USERNAME, GIT_TOKEN")
            sys.exit(1)

        auth_repo_url = private_repo_url.replace("https://", f"https://{git_username}:{git_token}@")
        branch_name = "main"

        # Prepare output directory
        output_path = Path(output_dir)
        output_path.mkdir(exist_ok=True)

        # Clone repository for comparison
        print("\n2. Preparing change detection...")
        if repo_path.exists():
            shutil.rmtree(repo_path)
        repo = git.Repo.clone_from(auth_repo_url, repo_path)
        repo.git.checkout(branch_name)

        # Read existing files from remote repository
        existing_files = {
            yaml_file.name: yaml_file.read_text()
            for yaml_file in repo_path.glob("*.yaml")
        }

        # Process new files from the core manifests and the enabled components
        print("\n3. Processing manifest files...")
        components = enabled_components(env_vars)
        print_components(components)
        new_files = {}
        manifest_files = enabled_manifests(components)
        
        # List of files present in local manifests
        local_manifest_names = set(source_file.name for source_file in manifest_files)
        
        # Identify files to remove (present in repo but not in local manifests)
        files_to_remove = set(existing_files.keys()) - local_manifest_names
        
        for source_file in manifest_files:
            try:
                processed_content = process_yaml(str(source_file), env_vars, components)
                # Validate YAML
                try:
                    list(yaml.safe_load_all(processed_content))
                    new_files[source_file.name] = processed_content
                    print(f"✓ Validated: {source_file.name}")
                except yaml.YAMLError as e:
                    print(f"⚠ Warning: Invalid YAML in {source_file.name}:")
                    print(str(e))
            except Exception as e:
                print(f"✗ Error processing {source_file.name}: {str(e)}")

        # Show change plan including removals
        print("\n4. Generating change plan...")
        if not show_changes(existing_files, new_files):
            # Show removal files if any
            if files_to_remove:
                print("\nFiles to be removed:")
                for file_to_remove in files_to_remove:
                    print(f"  - {file_to_remove}")
            else:
                print("\nNo changes to apply.")
                return

        # Fleet deletes from the cluster every resource that is no longer in the repository.
        # Renamed or moved files are fine: resources are matched by kind, namespace and name.
        deleted = resource_ids(existing_files.values()) - resource_ids(new_files.values())
        if deleted:
            print("\n\033[31mWARNING\033[0m: Fleet will DELETE these resources from the cluster:")
            for kind, namespace, name in sorted(deleted):
                print(f"  - {kind} {namespace}/{name}")
            print("This happens when a component is disabled or a resource is removed from the manifests.")

        # Request user confirmation
        if not confirm("\nDo you want to apply these changes? [y/N] "):
            print("\nOperation cancelled.")
            return

        # Apply changes
        print("\n5. Applying changes...")
        
        # Clean output directory
        for file in output_path.glob("*.yaml"):
            file.unlink()
        
        # Write new files
        for filename, content in new_files.items():
            (output_path / filename).write_text(content)
            print(f"✓ Created: {filename}")

        # Copy to repository and handle removals
        print("\n6. Updating repository...")
        
        # Remove files no longer present in local manifests
        for file_to_remove in files_to_remove:
            file_path = repo_path / file_to_remove
            if file_path.exists():
                file_path.unlink()
                print(f"✓ Removed: {file_to_remove}")

        # Copy new files
        for file in output_path.glob("*.yaml"):
            shutil.copy(file, repo_path / file.name)

        # Git operations
        repo.git.add(all=True)
        if repo.index.diff("HEAD") or repo.untracked_files or files_to_remove:
            try:
                commit_message = f"Auto-update: {datetime.datetime.now().isoformat()}"
                if files_to_remove:
                    commit_message += f"\n\nRemoved files:\n" + "\n".join(files_to_remove)
                repo.git.commit(m=commit_message)
                repo.remotes.origin.push(refspec=f"{branch_name}:{branch_name}")
                print("✓ Changes pushed successfully")
            except git.exc.GitCommandError as e:
                print(f"Failed to push changes: {str(e)}")
                sys.exit(1)

        print(f"""
Fleet operation completed successfully!
====================================
- Files processed: {len(new_files)}
- Files removed: {len(files_to_remove)}
- Repository: {private_repo_url}
- Branch: {branch_name}
""")

    except Exception as e:
        print(f"\nError during operation: {str(e)}")
        sys.exit(1)
    finally:
        # Cleanup
        if repo_path.exists():
            shutil.rmtree(repo_path)


def write_env_components(components, env_file='.env'):
    """Set OPTIONAL_COMPONENTS in .env, leaving every other line untouched"""
    line = f"OPTIONAL_COMPONENTS={','.join(components)}\n"
    lines = Path(env_file).read_text().splitlines(keepends=True)
    for i, existing in enumerate(lines):
        if existing.lstrip().startswith('OPTIONAL_COMPONENTS='):
            lines[i] = line
            break
    else:
        if lines and not lines[-1].endswith('\n'):
            lines[-1] += '\n'
        lines += ["\n# Optional components (see components.yaml)\n", line]
    Path(env_file).write_text(''.join(lines))

def choose_components():
    """Ask which optional components to enable and save the choice in .env"""
    env_vars = load_environment()
    definitions = load_component_definitions()
    current = parse_component_list(env_vars.get('OPTIONAL_COMPONENTS', ''))

    print("Choose the optional components (Enter keeps the current choice):\n")
    chosen = []
    for name, definition in definitions.items():
        requires = definition.get('requires', [])
        note = f" (requires {', '.join(requires)})" if requires else ""
        default = name in current
        answer = input(f"{name}: {definition['description']}{note} [{'Y/n' if default else 'y/N'}] ").strip().lower()
        if answer in ('y', 'yes') or (answer == '' and default):
            chosen.append(name)

    # Enable what the chosen components need
    added = True
    while added:
        added = False
        for name in list(chosen):
            for required in definitions[name].get('requires', []):
                if required not in chosen:
                    print(f"'{name}' requires '{required}': enabling it too")
                    chosen.append(required)
                    added = True
    chosen = [name for name in definitions if name in chosen]

    write_env_components(chosen)
    print(f"\nSaved in .env: OPTIONAL_COMPONENTS={','.join(chosen)}")

    _, errors = check_components(load_environment())
    if errors:
        print("\nBefore deploying, fix these in .env:")
        for error in errors:
            print(f"  - {error}")

def main():
    parser = argparse.ArgumentParser(description='Deploy OpenCitations Infrastructure')
    parser.add_argument('-i', '--init', action='store_true', help='Initialize infrastructure')
    parser.add_argument('-p', '--preview', help='Preview a manifest or preliminary file with variable substitution')
    parser.add_argument('-f', '--fleet', action='store_true', help='Create production-ready versions of the enabled manifests and push them to Fleet')
    parser.add_argument('-c', '--components', action='store_true', help='Choose the optional components and save the choice in .env')
    parser.add_argument('manifest', nargs='?', help='Specific manifest file to deploy')
    
    args = parser.parse_args()

    if args.components:
        choose_components()
    elif args.fleet:
        create_production_files_and_push()
    elif args.preview:
        preview_file(args.preview)
    elif args.init:
        init_infrastructure()
    elif args.manifest:
        deploy_manifest(args.manifest)
    else:
        deploy_all_manifests()

if __name__ == "__main__":
    main()