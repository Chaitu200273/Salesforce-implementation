import os
import glob
import csv
import json
import requests
import subprocess

DATA_DIR = "data"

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

def get_latest_api_version(instance_url):
    resp = requests.get(f"{instance_url}/services/data/")
    if resp.status_code == 200:
        versions = resp.json()
        return versions[-1]["version"]  # The last one is the latest
    else:
        raise Exception(f"Failed to retrieve API versions: {resp.status_code} - {resp.text}")

def get_cml_folders():
    return [
        d for d in os.listdir(DATA_DIR)
        if os.path.isdir(os.path.join(DATA_DIR, d))
    ]


def soql_str(value):
    """Quote a value for a SOQL IN list."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def query_all(query_url, headers, soql):
    """Run a SOQL query and follow nextRecordsUrl so no records are missed."""
    resp = requests.get(query_url, headers=headers, params={"q": soql})
    data = resp.json()
    if not isinstance(data, dict):
        print(f"❌ Query failed: {data}")
        return []
    records = data.get("records", [])
    base = query_url.split("/services/")[0]
    while data.get("nextRecordsUrl"):
        data = requests.get(base + data["nextRecordsUrl"], headers=headers).json()
        records.extend(data.get("records", []))
    return records


# === CSV Loader ===
def read_csv(filename, cml_folder=None):
    base = DATA_DIR if not cml_folder else os.path.join(DATA_DIR, cml_folder)
    with open(os.path.join(base, filename), newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# === REST: POST ===
def create_record(obj_name, record, access_token, instance_url, api_version):
    url = f"{instance_url}/services/data/v{api_version}/sobjects/{obj_name}/"

    record.pop("Id", None)
    resp = requests.post(url, headers=headers, json=record)
    if resp.status_code == 201:
        print(f"✅ Created {obj_name} → {record.get('Name', record.get('ApiName', '') )}")
        return resp.json()["id"]
    else:
        print(f"❌ Failed {obj_name}: {resp.status_code} - {resp.text}")
        return None
    
def upsert_expression_set(record, access_token, instance_url, api_version):
    obj_name = "ExpressionSet"
    api_name = record.get("ApiName")
    if not api_name:
        print("❌ ExpressionSet record missing ApiName. Skipping.")
        return None

    # Query to see if the ExpressionSet exists
    query_url = f"{instance_url}/services/data/v{api_version}/query"
    soql = f"SELECT Id FROM {obj_name} WHERE ApiName = '{api_name}'"
    resp = requests.get(query_url, headers=headers, params={"q": soql})

    if resp.status_code != 200:
        print(f"❌ Failed to query for ExpressionSet {api_name}: {resp.status_code} - {resp.text}")
        return None

    records = resp.json().get("records", [])
    record.pop("ExpressionSetDefinitionId", None)
    
    if records:
        # UPDATE (PATCH)
        record_id = records[0]["Id"]
        patch_url = f"{instance_url}/services/data/v{api_version}/sobjects/{obj_name}/{record_id}"
        record.pop("ApiName", None)  # Don't include ApiName in the body
        patch_resp = requests.patch(patch_url, headers=headers, json=record)
        record["ApiName"] = api_name  # 👈 Put it back
        if patch_resp.status_code in [204, 200]:
            print(f"🔁 Updated ExpressionSet → {api_name}")
            return record_id
        else:
            print(f"❌ Failed to update ExpressionSet: {patch_resp.status_code} - {patch_resp.text}")
            return None
    else:
        # CREATE (POST)
        print(f"➕ Creating new ExpressionSet → {api_name}")
        return create_record(obj_name, record, access_token, instance_url, api_version)


def upsert_esdcd(record, access_token, instance_url, api_version):
    obj_name = "ExpressionSetDefinitionContextDefinition"
    context_id = record.get("ContextDefinitionId")
    esd_id = record.get("ExpressionSetDefinitionId")

    if not context_id or not esd_id:
        print("❌ Missing ContextDefinitionId or ExpressionSetDefinitionId for ESDCD.")
        return None

    # Query for existence
    soql = f"""
        SELECT Id FROM {obj_name}
        WHERE ExpressionSetDefinitionId = '{esd_id}'
    """
    query_url = f"{instance_url}/services/data/v{api_version}/query"
    resp = requests.get(query_url, headers=headers, params={"q": soql.strip()})

    if resp.status_code != 200:
        print(f"❌ Query failed for ESDCD: {resp.status_code} - {resp.text}")
        return None

    found = resp.json().get("records", [])

    if found:
        record_id = found[0]["Id"]
        print("✅ ExpressionSetDefinitionContextDefinition already exists. Updating ContextDefinitionId...")

        # Only update ContextDefinitionId
        patch_url = f"{instance_url}/services/data/v{api_version}/sobjects/{obj_name}/{record_id}"
        patch_body = { "ContextDefinitionId": context_id }

        patch_resp = requests.patch(patch_url, headers=headers, json=patch_body)
        if patch_resp.status_code in [200, 204]:
            print(f"🔁 Updated ContextDefinitionId on existing ESDCD → {record_id}")
            return record_id
        else:
            print(f"❌ Failed to update ESDCD: {patch_resp.status_code} - {patch_resp.text}")
            return None

    print("➕ Creating ExpressionSetDefinitionContextDefinition")
    return create_record(obj_name, record, access_token, instance_url, api_version)


# === REST: PATCH blob ===
import base64

def upload_blob_via_patch(record_id, blob_path, access_token, instance_url, api_version):
    # Build the endpoint for the record (omitting the /ConstraintModel sub-path)
    url = f"{instance_url}/services/data/v{api_version}/sobjects/ExpressionSetDefinitionVersion/{record_id}"

    # Read blob as binary and base64 encode it
    with open(blob_path, "rb") as f:
        blob_data = f.read()
    encoded_blob = base64.b64encode(blob_data).decode("utf-8")
    # Prepare payload; the ConstraintModel field expects a base64 string.
    payload = {
        "ConstraintModel": encoded_blob
    }
    # Use PATCH to update the record
    resp = requests.patch(url, headers=headers, json=payload)
    if resp.status_code == 204:
        print(f"📦 Uploaded blob via PATCH → {record_id}")
    else:
        print(f"⚠️ Blob upload failed → {record_id}: {resp.status_code} - {resp.text}")

# === MAIN ===
def main():
    global access_token, instance_url, api_version, headers
    access_token, instance_url = get_default_org_auth()
    api_version = get_latest_api_version(instance_url) # e.g., '64.0'
    print(f"API Version is: {api_version}")
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json"
    }
    cml_folders = get_cml_folders()
    if not cml_folders:
        print("❌ No CML folders found under data/")
        return

    for cml in cml_folders:
        print(f"\n🚀 Importing CML: {cml}")

        CML_DIR = os.path.join(DATA_DIR, cml)
        BLOB_DIR = os.path.join(CML_DIR, "blobs")

        esdv = read_csv("ExpressionSetDefinitionVersion.csv", cml)[0]
        esdcd = read_csv("ExpressionSetDefinitionContextDefinition.csv", cml)[0]
        ess = read_csv("ExpressionSet.csv", cml)[0]
        esc_list = read_csv("ExpressionSetConstraintObj.csv", cml)

        # === Insert ExpressionSet
        ess.pop("Id", None)
        #ess_id = create_record("ExpressionSet", ess, access_token, instance_url, api_version)
        ess_id = upsert_expression_set(ess, access_token, instance_url, api_version)
        if not ess_id:
            print("❌ Could not create or update ExpressionSet. Aborting.")
            continue
    
        # Resolve ExpressionSetDefinitionVersion ID by DeveloperName
        devname = esdv["DeveloperName"]
        query_url = f"{instance_url}/services/data/v{api_version}/query"
        headers = { 
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json"
        }
        version = str(esdv.get("VersionNumber", "")).strip()
        if version.endswith(".0"):
            version = version[:-2]

        # Find the target version by the source version's DeveloperName first.
        # If the target names its versions differently, fall back to
        # definition DeveloperName (the folder name) + VersionNumber.
        q = f"SELECT Id FROM ExpressionSetDefinitionVersion WHERE DeveloperName = '{devname}'"
        resp = requests.get(query_url, headers=headers, params={"q": q})
        records = resp.json().get("records", []) if resp.status_code == 200 else []

        if not records and version:
            q = (f"SELECT Id, DeveloperName FROM ExpressionSetDefinitionVersion "
                 f"WHERE ExpressionSetDefinition.DeveloperName = '{cml}' AND VersionNumber = {version}")
            resp = requests.get(query_url, headers=headers, params={"q": q})
            records = resp.json().get("records", []) if resp.status_code == 200 else []
            if records:
                print(f"ℹ️ Target version for {cml} V{version} is '{records[0].get('DeveloperName')}'.")

        if not records:
            print(f"❌ Could not find ExpressionSetDefinitionVersion for {devname} (or {cml} V{version}) in the target org")
            continue
        esdv_id = records[0]["Id"]

        # === Insert ExpressionSetDefinitionContextDefinition
        apiname = ess["ApiName"]
        cd_apiname = esdcd.get("ContextDefinitionApiName", "").strip()
        if not cd_apiname:
            print("❌ Invalid ExpressionSetDefinitionContextDefinition: missing ContextDefinitionApiName.")
            print("⚠️ Please ensure your CML Expression Set is using an extended custom Context Definition.")
            continue
        
        esdcd.pop("ContextDefinitionApiName", None)
        esdcd.pop("ExpressionSetApiName", None)
        # Resolve ContextDefinition ID by DeveloperName
        q = f"SELECT Id FROM ContextDefinition WHERE DeveloperName = '{cd_apiname}'"
        resp = requests.get(query_url, headers=headers, params={"q": q})

        if resp.status_code != 200 or not resp.json().get("records"):
            print(f"❌ Could not find ContextDefinition for {cd_apiname}")
            continue
        cd_id = resp.json()["records"][0]["Id"]
        esdcd["ContextDefinitionId"] = cd_id
        
        # Resolve ExpressionSetDefinition ID by DeveloperName
        q = f"SELECT Id FROM ExpressionSetDefinition WHERE DeveloperName = '{apiname}'"
        resp = requests.get(query_url, headers=headers, params={"q": q})

        if resp.status_code != 200 or not resp.json().get("records"):
            print(f"❌ Could not find ExpressionSetDefinition for {apiname}")
            continue
        esd_id = resp.json()["records"][0]["Id"]
        esdcd["ExpressionSetDefinitionId"] = esd_id
        
        #create_record("ExpressionSetDefinitionContextDefinition", esdcd, access_token, instance_url, api_version)
        upsert_esdcd(esdcd, access_token, instance_url, api_version)

        # === Build lookup maps for ReferenceObjectId resolution ===
        print("🔁 Building legacy ID to Unique Key (UK) maps...")

        legacy_to_uk = {}
        product_names = set()
        classification_names = set()
        pcg_codes = set()
        prc_parent_names = set()
        product_component_groups = set()


        # Product2
        for row in read_csv("Product2.csv", cml):
            legacy_id = row["Id"]
            name = row["Name"]
            product_names.add(name)
            legacy_to_uk[legacy_id] = name  # UK for Product2 is just Name

        # ProductClassification
        for row in read_csv("ProductClassification.csv", cml):
            legacy_id = row["Id"]
            name = row["Name"]
            classification_names.add(name)
            legacy_to_uk[legacy_id] = name  # UK for Classification is just Name
            
        # A Product Component Group is matched by Code. Groups without a Code
        # are matched by Parent Product name + Group name instead.
        legacy_to_pcg_name = {}
        pcg_parent_names = set()
        pcg_rows = read_csv("ProductComponentGroup.csv", cml)
        for row in pcg_rows:
            legacy_id = row["Id"]
            code = (row.get("Code") or "").strip()
            parent = (row.get("ParentProduct.Name") or "").strip()
            group_name = (row.get("Name") or "").strip()
            if parent and group_name:
                legacy_to_pcg_name[legacy_id] = f"{parent}|{group_name}"
                pcg_parent_names.add(parent)
            if code:
                pcg_codes.add(code)
                legacy_to_uk[legacy_id] = f"PCG::{code}"
            else:
                print(f"ℹ️ ProductComponentGroup {legacy_id} ('{group_name}' in '{parent}') has no Code; "
                      f"matching it by parent product + group name.")

        # ProductRelatedComponent
        for row in read_csv("ProductRelatedComponent.csv", cml):
            legacy_id = row["Id"]
            uk = (
                row["ParentProduct.Name"] + "|" +
                (row.get("ChildProduct.Name") or "") + "|" +
                (row.get("ChildProductClassification.Name") or "") + "|" +
                (row.get("ProductRelationshipType.Name") or "") + "|" +
                (row.get("Sequence") or "")
            )
            prc_parent_names.add(row["ParentProduct.Name"])
            legacy_to_uk[legacy_id] = uk

        print("📡 Querying target org for new IDs...")

        headers = {"Authorization": f"Bearer {access_token}"}
        query_url = f"{instance_url}/services/data/v{api_version}/query"

        # Query target org for Product2

        uk_to_targetId_prod = {}

        if product_names:
            prod_filter = ",".join(f"'{n}'" for n in product_names)
            q1 = f"SELECT Id, Name FROM Product2 WHERE Name IN ({prod_filter})"
            resp1 = requests.get(query_url, headers=headers, params={"q": q1})

            data = resp1.json()
            if isinstance(data, dict):
                uk_to_targetId_prod = {
                    r["Name"]: r["Id"]
                    for r in data.get("records", [])
                }
            else:
                print(f"❌ Product2 query failed: {data}")
        
        # Query target org for existing ProductComponentGroup by Code
        uk_to_targetId_pcg = {}
        if pcg_codes:
            code_filter = ",".join(f"'{c}'" for c in pcg_codes)
            q_pcg = f"SELECT Id, Code FROM ProductComponentGroup WHERE Code IN ({code_filter})"
            resp_pcg = requests.get(query_url, headers=headers, params={"q": q_pcg})
            for r in resp_pcg.json().get("records", []):
                uk_to_targetId_pcg[r["Code"]] = r["Id"]

        # Target groups by Parent Product name + Group name (used when Code is
        # blank or not found). Only used when exactly one group matches.
        pcg_name_to_target_ids = {}
        if pcg_parent_names:
            parent_filter = ",".join(soql_str(n) for n in pcg_parent_names)
            q_pcg_name = ("SELECT Id, Name, ParentProduct.Name FROM ProductComponentGroup "
                          f"WHERE ParentProduct.Name IN ({parent_filter})")
            for r in query_all(query_url, headers, q_pcg_name):
                if not r.get("ParentProduct"):
                    continue
                key = f"{r['ParentProduct']['Name'].strip()}|{(r.get('Name') or '').strip()}"
                pcg_name_to_target_ids.setdefault(key, []).append(r["Id"])


        # Query target org for ProductClassification
        uk_to_targetId_class = {}
        if classification_names:
            class_filter = ",".join(f"'{n}'" for n in classification_names)
            q2 = f"SELECT Id, Name FROM ProductClassification WHERE Name IN ({class_filter})"
            resp2 = requests.get(query_url, headers=headers, params={"q": q2})
            uk_to_targetId_class = {r["Name"]: r["Id"] for r in resp2.json().get("records", [])}

        # Query target org for ProductRelatedComponent
        uk_to_targetId_prc = {}
        prc_no_seq_to_target_ids = {}

        if prc_parent_names:
            prc_filter = ",".join(soql_str(n) for n in prc_parent_names)
            q3 = f"""
            SELECT Id,
                ParentProduct.Name,
                ChildProduct.Name,
                ChildProductClassification.Name,
                ProductRelationshipType.Name, Sequence
            FROM ProductRelatedComponent
            WHERE ParentProduct.Name IN ({prc_filter})
            """
            prc_no_seq_to_target_ids = {}
            for r in query_all(query_url, headers, q3):
                if not r.get("ParentProduct"):
                    continue
                base_key = (
                    r["ParentProduct"]["Name"] + "|" +
                    (r["ChildProduct"]["Name"] if r.get("ChildProduct") else "") + "|" +
                    (r["ChildProductClassification"]["Name"] if r.get("ChildProductClassification") else "") + "|" +
                    (r["ProductRelationshipType"]["Name"] if r.get("ProductRelationshipType") else "")
                )
                seq = str(r["Sequence"]) if r.get("Sequence") is not None else ""
                uk_to_targetId_prc[base_key + "|" + seq] = r["Id"]
                prc_no_seq_to_target_ids.setdefault(base_key, []).append(r["Id"])

        print("🔁 Maps ready. Resolving ReferenceObjectIds...")


        # === Insert ExpressionSetConstraintObj
        print("📥 Importing ExpressionSetConstraintObj records...")

        # Step 1: Query all current ESC objects for the ExpressionSet
        esc_query = f"SELECT Id FROM ExpressionSetConstraintObj WHERE ExpressionSetId = '{ess_id}'"
        resp = requests.get(query_url, headers=headers, params={"q": esc_query})
        existing_esc_ids = [r["Id"] for r in resp.json().get("records", [])]

        import_failed = False
        new_count = 0

        for row in esc_list:
            row.pop("Id", None)
            row.pop("ExpressionSet.ApiName", None)
            row.pop("Name", None)
            row["ExpressionSetId"] = ess_id

            ref_id = row.get("ReferenceObjectId", "")
            resolved_id = None
            uk = legacy_to_uk.get(ref_id)

            if ref_id.startswith("01t"):
                resolved_id = uk_to_targetId_prod.get(uk)
            elif ref_id.startswith("11B") and uk_to_targetId_class:
                resolved_id = uk_to_targetId_class.get(uk)
            elif ref_id.startswith("0dS"):
                resolved_id = uk_to_targetId_prc.get(uk)
                if not resolved_id and uk:
                    # Sequence often differs between orgs: match without it if only one fits
                    candidates = prc_no_seq_to_target_ids.get(uk.rsplit("|", 1)[0], [])
                    if len(candidates) == 1:
                        resolved_id = candidates[0]
                        print(f"ℹ️ Matched related component '{uk}' ignoring Sequence.")
            elif ref_id.startswith("0y7"):
                pcg_code = uk.replace("PCG::", "") if uk else None
                resolved_id = uk_to_targetId_pcg.get(pcg_code) if pcg_code else None
                if not resolved_id:
                    name_key = legacy_to_pcg_name.get(ref_id)
                    candidates = pcg_name_to_target_ids.get(name_key, []) if name_key else []
                    if len(candidates) == 1:
                        resolved_id = candidates[0]
                    elif len(candidates) > 1:
                        print(f"⚠️ {len(candidates)} groups named '{name_key}' in target; can't tell which one.")
                    uk = uk or (f"group '{name_key}'" if name_key else None)

            if resolved_id:
                row["ReferenceObjectId"] = resolved_id
                if not create_record("ExpressionSetConstraintObj", row, access_token, instance_url, api_version):
                    import_failed = True
                else:
                    new_count += 1
            else:
                print(f"⚠️ Could not resolve ReferenceObjectId: {ref_id} → {uk} (not found in target org)")
                import_failed = True

        print(f"📊 {new_count} new ExpressionSetConstraintObj records created.")

        # Step 2: Decide whether to delete the old records
        if not import_failed:
            print(f"🗑️ Deleting {len(existing_esc_ids)} old ExpressionSetConstraintObj records...")
            for eid in existing_esc_ids:
                del_url = f"{instance_url}/services/data/v{api_version}/sobjects/ExpressionSetConstraintObj/{eid}"
                del_resp = requests.delete(del_url, headers=headers)
                if del_resp.status_code not in [200, 204]:
                    print(f"⚠️ Failed to delete {eid}: {del_resp.status_code} - {del_resp.text}")
            print("✅ Old records deleted.")
        else:
            print("⛔ Import encountered errors. Skipping deletion of existing ExpressionSetConstraintObj records.")
            print("⚠️ Warning: Target org now contains a mix of old and new constraints. Manual cleanup may be needed.")
            

        # === Upload Blob
        # Export saves the blob as ESDV_<definition DeveloperName>_V<version>.ffxblob,
        # and the folder is named after the definition DeveloperName.
        blob_file = os.path.join(BLOB_DIR, f"ESDV_{cml}_V{version}.ffxblob")
        if not os.path.exists(blob_file):
            found = sorted(glob.glob(os.path.join(BLOB_DIR, "*.ffxblob")))
            if len(found) == 1:
                blob_file = found[0]
        if os.path.exists(blob_file):
            upload_blob_via_patch(esdv_id, blob_file, access_token, instance_url, api_version)
        else:
            print(f"⚠️ Blob file missing: {blob_file}")

if __name__ == "__main__":
    main()
