import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { after, before, test } from "node:test";
import { initializeTestEnvironment, assertFails, assertSucceeds } from "@firebase/rules-unit-testing";
import { collection, deleteDoc, doc, getDoc, getDocs, setDoc } from "firebase/firestore";

let env;
let owner;
let other;
let guest;

before(async () => {
  assert.ok(process.env.FIRESTORE_EMULATOR_HOST, "run through firebase emulators:exec");
  env = await initializeTestEnvironment({
    projectId: "memnon-rules-test",
    firestore: { rules: readFileSync(new URL("../../firestore.rules", import.meta.url), "utf8") },
  });
  owner = env.authenticatedContext("owner").firestore();
  other = env.authenticatedContext("other").firestore();
  guest = env.unauthenticatedContext().firestore();
  await env.withSecurityRulesDisabled(async (context) => {
    const db = context.firestore();
    await setDoc(doc(db, "users", "owner"), { google_drive_token: "synthetic-secret" });
    await setDoc(doc(db, "users", "owner", "notes", "note1"), { text: "synthetic note" });
    await setDoc(doc(db, "eap_requests", "co-example"), { district: "example", state: "CO", count: 1 });
    await setDoc(doc(db, "eap_request_limits", "daily"), { date: "2027-01-01", count: 1 });
  });
});

after(async () => {
  if (env) await env.cleanup();
});

test("root profiles are inaccessible to every browser principal", async () => {
  for (const db of [owner, other, guest]) {
    await assertFails(getDoc(doc(db, "users", "owner")));
    await assertFails(setDoc(doc(db, "users", "owner"), { email: "founder@example.test" }));
  }
  await assertFails(getDoc(doc(owner, "users", "other")));
  await assertFails(setDoc(doc(owner, "users", "other"), { email: "teacher@example.com" }));
  await assertFails(deleteDoc(doc(owner, "users", "owner")));
});

test("owner-only notes access survives the root denial", async () => {
  await assertSucceeds(getDoc(doc(owner, "users", "owner", "notes", "note1")));
  await assertSucceeds(setDoc(doc(owner, "users", "owner", "notes", "note2"), { text: "synthetic" }));
  await assertFails(getDoc(doc(other, "users", "owner", "notes", "note1")));
  await assertFails(setDoc(doc(other, "users", "owner", "notes", "note1"), { text: "changed" }));
  await assertFails(getDoc(doc(guest, "users", "owner", "notes", "note1")));
});

test("the EAP request queue is closed to every browser principal", async () => {
  for (const db of [owner, other, guest]) {
    for (const [name, id] of [["eap_requests", "co-example"], ["eap_request_limits", "daily"]]) {
      await assertFails(getDoc(doc(db, name, id)));
      await assertFails(getDocs(collection(db, name)));
      await assertFails(setDoc(doc(db, name, id), { count: 0 }));
      await assertFails(setDoc(doc(db, name, "new"), { count: 1 }));
      await assertFails(deleteDoc(doc(db, name, id)));
    }
  }
});
