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


# === ProductRelatedComponent matching ===
# Keys from strictest to loosest. A key is used only if exactly ONE target
# component matches it, so two components never map to the same record.
PRC_LEVELS = [
    ("exact", ("parent", "group", "child", "cls", "rel", "seq")),
    ("no sequence", ("parent", "group", "child", "cls", "rel")),
    ("no group", ("parent", "child", "cls", "rel", "seq")),
    ("no group, no sequence", ("parent", "child", "cls", "rel")),
]


def prc_match_keys(parts):
    for level, fields in PRC_LEVELS:
        yield level, "|".join(parts.get(f, "") for f in fields)


def resolve_prc(parts, prc_index):
    """Return (target_id or None, note or None)."""
    ambiguous = None
    for level, key in prc_match_keys(parts):
        ids = prc_index.get((level, key), [])
        if len(ids) == 1:
            note = None if level == "exact" else f"ℹ️ Matched related component ignoring {level.replace('no ', '')}"
            return ids[0], note
        if len(ids) > 1 and ambiguous is None:
            ambiguous = (level, len(ids))
    if ambiguous:
        return None, f"⚠️ {ambiguous[1]} related components in target fit ({ambiguous[0]} match); can't tell which one"
    return None, None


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
        legacy_product = {}   # source Id -> (Name, ProductCode)
        product_codes = set()
        for row in read_csv("Product2.csv", cml):
            legacy_id = row["Id"]
            name = row["Name"]
            code = (row.get("ProductCode") or "").strip()
            product_names.add(name)
            if code:
                product_codes.add(code)
            legacy_product[legacy_id] = (name, code)
            legacy_to_uk[legacy_id] = name if not code else f"{name} [{code}]"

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
        # Matched by parent bundle + component group + child + relationship type + sequence.
        legacy_prc_parts = {}
        for row in read_csv("ProductRelatedComponent.csv", cml):
            legacy_id = row["Id"]
            parts = {
                "parent": (row.get("ParentProduct.Name") or "").strip(),
                "group": (row.get("ProductComponentGroup.Name") or "").strip(),
                "child": (row.get("ChildProduct.Name") or "").strip(),
                "cls": (row.get("ChildProductClassification.Name") or "").strip(),
                "rel": (row.get("ProductRelationshipType.Name") or "").strip(),
                "seq": (row.get("Sequence") or "").strip(),
            }
            if parts["seq"].endswith(".0"):
                parts["seq"] = parts["seq"][:-2]
            legacy_prc_parts[legacy_id] = parts
            prc_parent_names.add(parts["parent"])
            legacy_to_uk[legacy_id] = (f"{parts['parent']} > {parts['group'] or '?'} > "
                                       f"{parts['child'] or parts['cls']} ({parts['rel']}, seq {parts['seq'] or '-'})")

        print("📡 Querying target org for new IDs...")

        headers = {"Authorization": f"Bearer {access_token}"}
        query_url = f"{instance_url}/services/data/v{api_version}/query"

        # Query target org for Product2

        target_products = []

        if product_names:
            where = f"Name IN ({','.join(soql_str(n) for n in product_names)})"
            if product_codes:
                where += f" OR ProductCode IN ({','.join(soql_str(c) for c in product_codes)})"
            q1 = f"SELECT Id, Name, ProductCode, IsActive FROM Product2 WHERE {where}"
            target_products = query_all(query_url, headers, q1)

        # Query target org for existing ProductComponentGroup by Code
        target_parent_of = {}   # target group/component Id -> product Ids it belongs to
        uk_to_targetId_pcg = {}
        if pcg_codes:
            code_filter = ",".join(f"'{c}'" for c in pcg_codes)
            q_pcg = f"SELECT Id, Code, ParentProductId FROM ProductComponentGroup WHERE Code IN ({code_filter})"
            for r in query_all(query_url, headers, q_pcg):
                uk_to_targetId_pcg[r["Code"]] = r["Id"]
                if r.get("ParentProductId"):
                    target_parent_of[r["Id"]] = {r["ParentProductId"]}

        # Target groups by Parent Product name + Group name (used when Code is
        # blank or not found). Only used when exactly one group matches.
        pcg_name_to_target_ids = {}
        if pcg_parent_names:
            parent_filter = ",".join(soql_str(n) for n in pcg_parent_names)
            q_pcg_name = ("SELECT Id, Name, ParentProductId, ParentProduct.Name FROM ProductComponentGroup "
                          f"WHERE ParentProduct.Name IN ({parent_filter})")
            for r in query_all(query_url, headers, q_pcg_name):
                if r.get("ParentProductId"):
                    target_parent_of[r["Id"]] = {r["ParentProductId"]}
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
        prc_index = {}   # (match level, key) -> [target Ids]

        if prc_parent_names:
            prc_filter = ",".join(soql_str(n) for n in prc_parent_names)
            q3 = f"""
            SELECT Id,
                ParentProduct.Name,
                ChildProduct.Name,
                ChildProductClassification.Name,
                ProductRelationshipType.Name, Sequence,
                ProductComponentGroup.Name, ParentProductId, ChildProductId
            FROM ProductRelatedComponent
            WHERE ParentProduct.Name IN ({prc_filter})
            """
            for r in query_all(query_url, headers, q3):
                if not r.get("ParentProduct"):
                    continue
                t = {
                    "parent": (r["ParentProduct"]["Name"] or "").strip(),
                    "group": ((r.get("ProductComponentGroup") or {}).get("Name") or "").strip(),
                    "child": ((r.get("ChildProduct") or {}).get("Name") or "").strip(),
                    "cls": ((r.get("ChildProductClassification") or {}).get("Name") or "").strip(),
                    "rel": ((r.get("ProductRelationshipType") or {}).get("Name") or "").strip(),
                    "seq": str(r["Sequence"]) if r.get("Sequence") is not None else "",
                }
                for level, key in prc_match_keys(t):
                    prc_index.setdefault((level, key), []).append(r["Id"])
                target_parent_of[r["Id"]] = {x for x in (r.get("ParentProductId"), r.get("ChildProductId")) if x}

        print("🔁 Maps ready. Resolving ReferenceObjectIds...")


        # === Insert ExpressionSetConstraintObj
        print("📥 Importing ExpressionSetConstraintObj records...")

        # Step 1: Delete ALL existing constraint records of this ExpressionSet first,
        # so a re-run never leaves old and new records side by side.
        esc_query = f"SELECT Id FROM ExpressionSetConstraintObj WHERE ExpressionSetId = '{ess_id}'"
        existing_esc_ids = [r["Id"] for r in query_all(query_url, headers, esc_query)]
        print(f"🗑️ Deleting {len(existing_esc_ids)} existing ExpressionSetConstraintObj records...")
        delete_failed = 0
        for i in range(0, len(existing_esc_ids), 200):
            batch = existing_esc_ids[i:i + 200]
            del_url = f"{instance_url}/services/data/v{api_version}/composite/sobjects"
            del_resp = requests.delete(del_url, headers=headers,
                                       params={"ids": ",".join(batch), "allOrNone": "false"})
            if del_resp.status_code != 200:
                print(f"❌ Delete request failed: {del_resp.status_code} - {del_resp.text}")
                delete_failed += len(batch)
                continue
            for res in del_resp.json():
                if not res.get("success"):
                    delete_failed += 1
                    errs = res.get("errors") or [{}]
                    print(f"❌ Failed to delete {res.get('id')}: {errs[0].get('message')}")
        if delete_failed:
            print(f"❌ {delete_failed} existing records could not be deleted. "
                  f"Skipping {cml} so no duplicates are created.")
            continue
        print(f"✅ Deleted {len(existing_esc_ids)} existing records.")

        # Step 2: Create the constraint records from the source org
        import_failed = False
        new_count = 0
        unresolved = []

        def resolve_ref(ref_id, quiet=False):
            """Return (target Id or None, label for messages)."""
            uk = legacy_to_uk.get(ref_id)
            resolved_id = None
            if ref_id.startswith("01t"):
                resolved_id = product_resolution.get(ref_id)
            elif ref_id.startswith("11B") and uk_to_targetId_class:
                resolved_id = uk_to_targetId_class.get(uk)
            elif ref_id.startswith("0dS"):
                parts = legacy_prc_parts.get(ref_id)
                if parts:
                    resolved_id, note = resolve_prc(parts, prc_index)
                    if note and not quiet:
                        print(f"{note}: {uk}")
            elif ref_id.startswith("0y7"):
                pcg_code = uk.replace("PCG::", "") if uk else None
                resolved_id = uk_to_targetId_pcg.get(pcg_code) if pcg_code else None
                if not resolved_id:
                    name_key = legacy_to_pcg_name.get(ref_id)
                    candidates = pcg_name_to_target_ids.get(name_key, []) if name_key else []
                    if len(candidates) == 1:
                        resolved_id = candidates[0]
                    elif len(candidates) > 1 and not quiet:
                        print(f"⚠️ {len(candidates)} groups named '{name_key}' in target; can't tell which one.")
                    uk = uk or (f"group '{name_key}'" if name_key else None)
            return resolved_id, uk

        # Pass 1: products that the CML's matched groups/components belong to
        product_resolution = {}
        structural_ids = set()
        for row in esc_list:
            ref = row.get("ReferenceObjectId", "")
            if ref.startswith(("0y7", "0dS")):
                rid, _ = resolve_ref(ref, quiet=True)
                if rid:
                    structural_ids |= target_parent_of.get(rid, set())

        # Pass 2: pick the target product for each source product
        by_name, by_code = {}, {}
        for p in target_products:
            by_name.setdefault(p["Name"], []).append(p)
            if p.get("ProductCode"):
                by_code.setdefault(p["ProductCode"], []).append(p)

        def describe(cands):
            return "; ".join(f"{c['Id']} code={c.get('ProductCode') or '-'} "
                             f"{'active' if c.get('IsActive') else 'inactive'}" for c in cands)

        for legacy_id, (name, code) in legacy_product.items():
            chosen, how = None, None
            if code and len(by_code.get(code, [])) == 1:
                chosen, how = by_code[code][0], "Product Code"
            else:
                cands = by_name.get(name, [])
                if code:
                    same_code = [c for c in cands if c.get("ProductCode") == code]
                    if len(same_code) == 1:
                        chosen, how = same_code[0], "name + Product Code"
                if not chosen and len(cands) == 1:
                    chosen = cands[0]
                if not chosen and cands:
                    in_bundle = [c for c in cands if c["Id"] in structural_ids]
                    active = [c for c in cands if c.get("IsActive")]
                    if len(in_bundle) == 1:
                        chosen, how = in_bundle[0], "bundle structure"
                    elif len(active) == 1:
                        chosen, how = active[0], "only active one"
                    else:
                        print(f"⚠️ {len(cands)} products named '{name}' in target and none stands out: {describe(cands)}")
            if chosen:
                product_resolution[legacy_id] = chosen["Id"]
                if how and len(by_name.get(name, [])) > 1:
                    print(f"ℹ️ '{name}': {len(by_name[name])} products with this name in target; "
                          f"using {chosen['Id']} (matched by {how}).")

        # Pass 3: create the records
        for row in esc_list:
            row.pop("Id", None)
            row.pop("ExpressionSet.ApiName", None)
            row.pop("Name", None)
            row["ExpressionSetId"] = ess_id

            ref_id = row.get("ReferenceObjectId", "")
            resolved_id, uk = resolve_ref(ref_id)

            if resolved_id:
                row["ReferenceObjectId"] = resolved_id
                if not create_record("ExpressionSetConstraintObj", row, access_token, instance_url, api_version):
                    import_failed = True
                else:
                    new_count += 1
            else:
                print(f"⚠️ Could not resolve ReferenceObjectId: {ref_id} → {uk} "
                      f"(not found in target org, or several match: see warnings above)")
                unresolved.append(f"{ref_id} → {uk}")
                import_failed = True

        print(f"📊 {new_count} of {len(esc_list)} ExpressionSetConstraintObj records created.")
        if import_failed:
            print(f"⛔ {len(esc_list) - new_count} constraint records could not be created for {cml}:")
            for item in unresolved:
                print(f"   - {item}")
            print("   Fix these in the target org (or source) and run the migration again.")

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
