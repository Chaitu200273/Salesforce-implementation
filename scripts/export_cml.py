import subprocess
import requests
import csv
import os
import json
import argparse

# === Parse Arguments ===
parser = argparse.ArgumentParser(description="Export metadata/data for one or more Expression Set Definitions & Version")
parser.add_argument(
    "--developerNames", type=str, required=True,
    help="Comma-separated DeveloperNames of Expression Set Definitions (e.g. ProductQualification,OtherESD)"
)
parser.add_argument("--version", type=str, default="1", help="Version number (e.g. 1)")
args = parser.parse_args()

dev_names = [d.strip() for d in args.developerNames.split(",") if d.strip()]
version_num = args.version.strip()


# === API Version resolver helper ===
def get_latest_api_version(instance_url):
    resp = requests.get(f"{instance_url}/services/data/")
    if resp.status_code == 200:
        versions = resp.json()
        return versions[-1]["version"]  # Use latest version
    else:
        raise Exception(f"Failed to retrieve API versions: {resp.status_code} - {resp.text}")


def _looks_like_token(value):
    return isinstance(value, str) and value.startswith("00D") and "!" in value


def _find_token(obj):
    """Find an access token anywhere in a CLI JSON result."""
    if _looks_like_token(obj):
        return obj
    if isinstance(obj, dict):
        for key in ("accessToken", "token", "value"):
            if _looks_like_token(obj.get(key)):
                return obj[key]
        for v in obj.values():
            found = _find_token(v)
            if found:
                return found
    if isinstance(obj, list):
        for v in obj:
            found = _find_token(v)
            if found:
                return found
    return None


def get_default_org_auth():
    """Return (access_token, instance_url) for the CLI's default org.

    Newer Salesforce CLI versions hide the access token in 'sf org display',
    so the token comes from 'sf org auth show-access-token' instead. Older
    CLI versions without that command fall back to 'sf org display'.
    """
    try:
        result = subprocess.run(
            ["sf", "org", "display", "--json"],
            check=True,
            capture_output=True,
            text=True
        )
        info = json.loads(result.stdout)["result"]
        instance_url = info["instanceUrl"]
        username = info.get("username", "")
    except Exception as e:
        raise Exception("❌ Failed to get default org info. Is org logged in?") from e

    token = None
    try:
        result = subprocess.run(
            ["sf", "org", "auth", "show-access-token", "--json"],
            check=True,
            capture_output=True,
            text=True
        )
        token = _find_token(json.loads(result.stdout).get("result"))
    except Exception:
        token = None

    if not token:
        token = info.get("accessToken") if _looks_like_token(info.get("accessToken")) else None

    if not token:
        raise Exception("❌ Could not get an access token for the default org.")

    print(f"🔐 Using org: {username} @ {instance_url}")
    return token, instance_url


# === Nested child reader helper ===
def get_field_value(rec, field):
    if "." in field:
        parent, child = field.split(".", 1)
        parent_obj = rec.get(parent)
        if parent_obj and isinstance(parent_obj, dict):
            return parent_obj.get(child, "")
        return ""
    return rec.get(field, "")


# === Export CSV Helper ===
def export_to_csv(query, filename, fields, access_token, instance_url):
    print(f"📦 Exporting: {filename}")
    print("🔍 SOQL Query:", query.strip())

    api_version = get_latest_api_version(instance_url)
    endpoint = f"{instance_url}/services/data/v{api_version}/query"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json"
    }

    response = requests.get(endpoint, headers=headers, params={"q": query})
    if response.status_code != 200:
        print(f"❌ API Error ({filename}): {response.status_code}")
        print(response.text)
        return

    records = response.json().get("records", [])
    print(f"✅ {len(records)} records fetched for {filename}")

    os.makedirs(os.path.dirname(filename), exist_ok=True)
    with open(filename, mode="w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(fields)
        for rec in records:
            writer.writerow([get_field_value(rec, f) for f in fields])

    print(f"📄 Saved to {filename}\n")


# === Blob Download Helper (uses default org) ===
def download_constraint_model_blobs(folder, api_name_versioned, dev_name, version_num, access_token, instance_url):
    print("📥 Downloading ConstraintModel blobs from DEFAULT org...")
    headers = {"Authorization": f"Bearer {access_token}"}
    blob_dir = os.path.join(folder, "blobs")
    os.makedirs(blob_dir, exist_ok=True)

    # The CSV already holds only this definition's requested version, so use its
    # row whatever the version's DeveloperName is. Some orgs don't name versions
    # "<DeveloperName>_V<n>", and those rows used to be skipped without a message.
    input_csv = os.path.join(folder, "ExpressionSetDefinitionVersion.csv")
    with open(input_csv, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    if not rows:
        print(f"❌ No ExpressionSetDefinitionVersion found for {dev_name} V{version_num}. Check the name and version.")
        return

    saved = False
    for row in rows:
        version_dev_name = row.get("DeveloperName", "")
        if version_dev_name != api_name_versioned:
            print(f"ℹ️ Version DeveloperName is '{version_dev_name}' (expected '{api_name_versioned}'). Using it anyway.")
        blob_url = row.get("ConstraintModel", "")
        if not blob_url or not blob_url.startswith("/services"):
            print(f"⚠️ Invalid blob URL: {blob_url!r} on version '{version_dev_name}'. Is any CML saved on this version?")
            continue
        full_url = instance_url + blob_url
        print(f"🌐 Fetching blob from: {full_url}")
        resp = requests.get(full_url, headers=headers)
        if resp.status_code == 200:
            file_path = os.path.join(blob_dir, f"ESDV_{dev_name}_V{version_num}.ffxblob")
            with open(file_path, "wb") as out_file:
                out_file.write(resp.content)
            print(f"✅ Saved blob: {file_path} ({len(resp.content)} bytes)")
            saved = True
        else:
            print(f"❌ Failed to fetch blob: {resp.status_code} - {resp.text}")

    if not saved:
        print(f"❌ No CML blob downloaded for {dev_name} V{version_num}.")


# === Filtering Helper ===
def get_reference_ids_by_prefix(filename, prefix):
    ids = set()
    try:
        with open(filename, newline='') as csvfile:
            reader = csv.DictReader(csvfile)
            for row in reader:
                ref_id = row.get("ReferenceObjectId", "")
                if ref_id.startswith(prefix):
                    ids.add(ref_id)
    except Exception as e:
        print(f"❌ Could not process {filename} for prefix {prefix}: {e}")
    return list(ids)


# === Single CML Export Function ===
def export_single_cml(dev_name, version_num):
    api_name_versioned = f"{dev_name}_V{version_num}"
    folder = os.path.join("data", dev_name)
    os.makedirs(folder, exist_ok=True)

    access_token, instance_url = get_default_org_auth()

    # Export ExpressionSetDefinitionVersion
    export_to_csv(
        query=f"""
            SELECT ConstraintModel, DeveloperName, ExpressionSetDefinition.DeveloperName, ExpressionSetDefinitionId, Id, Language,
                   MasterLabel, Status, VersionNumber
            FROM ExpressionSetDefinitionVersion
            WHERE ExpressionSetDefinition.DeveloperName = '{dev_name}'
              AND VersionNumber = {version_num}
        """,
        filename=os.path.join(folder, "ExpressionSetDefinitionVersion.csv"),
        fields=[
            "ConstraintModel", "DeveloperName", "ExpressionSetDefinition.DeveloperName",
            "ExpressionSetDefinitionId", "Id", "Language",
            "MasterLabel", "Status", "VersionNumber"
        ],
        access_token=access_token,
        instance_url=instance_url
    )

    # Export ExpressionSetDefinitionContextDefinition
    export_to_csv(
        query=f"""
            SELECT ContextDefinitionApiName, ContextDefinitionId, ExpressionSetApiName, ExpressionSetDefinitionId
            FROM ExpressionSetDefinitionContextDefinition
            WHERE ExpressionSetDefinition.DeveloperName = '{dev_name}'
        """,
        filename=os.path.join(folder, "ExpressionSetDefinitionContextDefinition.csv"),
        fields=[
            "ContextDefinitionApiName", "ContextDefinitionId", "ExpressionSetApiName", "ExpressionSetDefinitionId"
        ],
        access_token=access_token,
        instance_url=instance_url
    )

    # Export ExpressionSet
    export_to_csv(
        query=f"""
            SELECT ApiName, Description, ExpressionSetDefinitionId, Id,
                   InterfaceSourceType, Name, ResourceInitializationType, UsageType
            FROM ExpressionSet
            WHERE ExpressionSetDefinition.DeveloperName = '{dev_name}'
        """,
        filename=os.path.join(folder, "ExpressionSet.csv"),
        fields=[
            "ApiName", "Description", "ExpressionSetDefinitionId", "Id",
            "InterfaceSourceType", "Name", "ResourceInitializationType", "UsageType"
        ],
        access_token=access_token,
        instance_url=instance_url
    )

    # Export ExpressionSetConstraintObj
    export_to_csv(
        query=f"""
            SELECT Name, ExpressionSetId, ExpressionSet.ApiName, ReferenceObjectId, ConstraintModelTag, ConstraintModelTagType
            FROM ExpressionSetConstraintObj
            WHERE ExpressionSet.ApiName = '{dev_name}'
        """,
        filename=os.path.join(folder, "ExpressionSetConstraintObj.csv"),
        fields=[
            "Name", "ExpressionSetId", "ExpressionSet.ApiName",
            "ReferenceObjectId", "ConstraintModelTag", "ConstraintModelTagType"
        ],
        access_token=access_token,
        instance_url=instance_url
    )

    # === Supporting Objects ===
    print("🔍 Filtering ReferenceObjectIds...")
    esc_file = os.path.join(folder, "ExpressionSetConstraintObj.csv")
    product_ids = get_reference_ids_by_prefix(esc_file, "01t")
    classification_ids = get_reference_ids_by_prefix(esc_file, "11B")
    component_ids = get_reference_ids_by_prefix(esc_file, "0dS")
    group_ids = get_reference_ids_by_prefix(esc_file, "0y7")

    def build_id_query(obj_name, ids):
        if not ids:
            return f"SELECT Id, Name FROM {obj_name} WHERE Id = '000000000000000AAA'"  # dummy no-match
        joined = ",".join(f"'{x}'" for x in ids)
        return f"SELECT Id, Name FROM {obj_name} WHERE Id IN ({joined})"

    # Product2
    export_to_csv(
        query=("SELECT Id, Name, ProductCode FROM Product2 WHERE Id IN (%s)" % ",".join(f"'{i}'" for i in product_ids))
              if product_ids else "SELECT Id, Name, ProductCode FROM Product2 WHERE Id = '000000000000000AAA'",
        filename=os.path.join(folder, "Product2.csv"),
        fields=["Id", "Name", "ProductCode"],
        access_token=access_token,
        instance_url=instance_url
    )

    # ProductComponentGroup
    export_to_csv(
        query="""SELECT Id, Name,Code, ParentProductId, ParentProduct.Name, Sequence
                 FROM ProductComponentGroup
                 WHERE Id IN (%s)
              """ % ",".join(f"'{i}'" for i in group_ids) if group_ids else "SELECT Id, Name FROM ProductComponentGroup WHERE Id = '000000000000000AAA'",
        filename=os.path.join(folder, "ProductComponentGroup.csv"),
        fields=["Id", "Name", "ParentProductId", "ParentProduct.Name", "Code", "Sequence"],
        access_token=access_token,
        instance_url=instance_url
    )

    # ProductRelatedComponent
    export_to_csv(
        query="""SELECT Id, Name,
                        ParentProductId, ParentProduct.Name,
                        ChildProductId, ChildProduct.Name,
                        ChildProductClassificationId, ChildProductClassification.Name,
                        ProductRelationshipTypeId, ProductRelationshipType.Name, Sequence,
                        ProductComponentGroupId, ProductComponentGroup.Name
                 FROM ProductRelatedComponent
                 WHERE Id IN (%s)
              """ % ",".join(f"'{i}'" for i in component_ids) if component_ids else "SELECT Id, Name FROM ProductRelatedComponent WHERE Id = '000000000000000AAA'",
        filename=os.path.join(folder, "ProductRelatedComponent.csv"),
        fields=[
            "Id", "Name",
            "ParentProductId", "ParentProduct.Name",
            "ChildProductId", "ChildProduct.Name",
            "ChildProductClassificationId", "ChildProductClassification.Name",
            "ProductRelationshipTypeId", "ProductRelationshipType.Name", "Sequence",
            "ProductComponentGroupId", "ProductComponentGroup.Name"
        ],
        access_token=access_token,
        instance_url=instance_url
    )

    # --- Extract ProductClassification IDs from PRC ---
    classification_ids = set(classification_ids)

    prc_csv = os.path.join(folder, "ProductRelatedComponent.csv")
    with open(prc_csv, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            cid = row.get("ChildProductClassificationId", "")
            if cid and cid.startswith("11B"):
                classification_ids.add(cid)

    classification_ids = list(classification_ids)

    export_to_csv(
    query=build_id_query("ProductClassification", classification_ids),
    filename=os.path.join(folder, "ProductClassification.csv"),
    fields=["Id", "Name"],
    access_token=access_token,
    instance_url=instance_url
)

    # Download blobs
    download_constraint_model_blobs(folder, api_name_versioned, dev_name, version_num, access_token, instance_url)


# === Run for all developer names ===
for dev_name in dev_names:
    export_single_cml(dev_name, version_num)

print("\n✅ All requested Expression Set Definitions exported successfully.")
