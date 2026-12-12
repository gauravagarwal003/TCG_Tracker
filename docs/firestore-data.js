/**
 * firestore-data.js - Firestore CRUD operations for TCG Tracker
 * 
 * Handles owner collections:
 * - users/{uid}/transactions
 * - users/{uid}/holdings (derived view)
 */

import {
    getFirestore,
    collection,
    query,
    where,
    getDocs,
    getDoc,
    setDoc,
    updateDoc,
    deleteDoc,
    doc,
    writeBatch,
} from "https://www.gstatic.com/firebasejs/10.12.5/firebase-firestore.js";

let db = null;

export const LEGACY_OWNER_EMAIL = "gagarwal003@gmail.com";
const LEGACY_SEED_URLS = [
    "https://raw.githubusercontent.com/gauravagarwal003/TCG_Tracker/main/transactions.json",
    "data/transactions.json",
];

export function initDB(firebaseDB) {
    db = firebaseDB;
    if (typeof window !== "undefined") {
        window.__TCG_FIRESTORE_DB__ = firebaseDB;
    }
}

export function getDb() {
    if (db) return db;
    if (typeof window !== "undefined") {
        if (window.TCGFirebase?.db) {
            db = window.TCGFirebase.db;
            return db;
        }
        if (window.__TCG_FIRESTORE_DB__) {
            db = window.__TCG_FIRESTORE_DB__;
            return db;
        }
    }
    return null;
}

function getEffectiveUid(uid) {
    if (uid) return uid;
    if (typeof window !== "undefined") {
        return window.TCGAuth?.getCurrentUser?.()?.uid
            || window.TCGFirebase?.auth?.currentUser?.uid
            || sessionStorage.getItem("tcg_user_id")
            || null;
    }
    return null;
}

async function ensureUserDoc(uid) {
    const activeDb = getDb();
    const effectiveUid = getEffectiveUid(uid);
    if (!activeDb || !effectiveUid) return;
    try {
        const userRef = doc(activeDb, "users", effectiveUid);
        await setDoc(userRef, {
            updated_at: new Date().toISOString(),
        }, { merge: true });
    } catch (err) {
        console.warn("User root document update skipped or restricted by rules:", err);
    }
}

function deduplicatePhrase(name) {
    if (!name) return '';
    let words = String(name).split(/\s+/).filter(Boolean);
    let i = 0;
    while (i < words.length) {
        let matchedK = 0;
        for (let k = Math.floor((words.length - i) / 2); k >= 1; k--) {
            let seq1 = words.slice(i, i + k).map(w => w.toLowerCase()).join(' ');
            let seq2 = words.slice(i + k, i + 2 * k).map(w => w.toLowerCase()).join(' ');
            if (seq1 === seq2) {
                matchedK = k;
                break;
            }
        }
        if (matchedK > 0) {
            words.splice(i, matchedK);
        } else {
            i++;
        }
    }
    return words.join(' ');
}

/**
 * Get current user's transactions
 */
export async function getUserTransactions(uid) {
    const activeDb = getDb();
    const effectiveUid = getEffectiveUid(uid);
    if (!activeDb || !effectiveUid) return [];
    try {
        const txnsRef = collection(activeDb, `users/${effectiveUid}/transactions`);
        const q = query(txnsRef);
        const snapshot = await getDocs(q);
        const cleanItem = (item) => item ? { ...item, name: deduplicatePhrase(item.name) } : item;
        return snapshot.docs.map((doc) => {
            const data = doc.data() || {};
            return {
                id: doc.id,
                ...data,
                items: Array.isArray(data.items) ? data.items.map(cleanItem) : data.items,
                items_out: Array.isArray(data.items_out) ? data.items_out.map(cleanItem) : data.items_out,
                items_in: Array.isArray(data.items_in) ? data.items_in.map(cleanItem) : data.items_in,
            };
        }).sort((a, b) => String(b.date_received || '').localeCompare(String(a.date_received || '')));
    } catch (error) {
        console.error("Error loading transactions:", error);
        return [];
    }
}

export async function getTransactionById(uid, txnId) {
    const activeDb = getDb();
    const effectiveUid = getEffectiveUid(uid);
    if (!activeDb || !effectiveUid || !txnId) return null;
    try {
        const txnRef = doc(activeDb, `users/${effectiveUid}/transactions`, txnId);
        const snapshot = await getDoc(txnRef);
        if (!snapshot.exists()) return null;
        return {
            id: snapshot.id,
            ...snapshot.data(),
        };
    } catch (error) {
        console.error("Error loading transaction:", error);
        return null;
    }
}

export async function hasUserTransactions(uid) {
    const activeDb = getDb();
    const effectiveUid = getEffectiveUid(uid);
    if (!activeDb || !effectiveUid) return false;
    const txnsRef = collection(activeDb, `users/${effectiveUid}/transactions`);
    const snapshot = await getDocs(query(txnsRef));
    return !snapshot.empty;
}

export async function ensureLegacyDataSeeded(user) {
    const activeDb = getDb();
    if (!activeDb || !user || user.email !== LEGACY_OWNER_EMAIL) {
        return false;
    }

    // Seeding is a best-effort helper. It should never block dashboard loading.
    try {
        const seededRef = doc(activeDb, `users/${user.uid}/meta`, "seeded");
        const seededSnapshot = await getDoc(seededRef);
        if (seededSnapshot.exists() && seededSnapshot.data()?.legacy_seeded) {
            return false;
        }

        if (await hasUserTransactions(user.uid)) {
            // User already has data; no need to write meta marker (may be denied by rules).
            return false;
        }

        let legacyTransactions = null;
        for (const url of LEGACY_SEED_URLS) {
            try {
                const response = await fetch(url + (url.includes("?") ? "" : "?cb=" + Date.now()));
                if (!response.ok) continue;
                const parsed = await response.json();
                if (Array.isArray(parsed) && parsed.length > 0) {
                    legacyTransactions = parsed;
                    break;
                }
            } catch (error) {
                // try next source
            }
        }

        if (!legacyTransactions) {
            throw new Error("Could not load legacy transactions to seed your account.");
        }

        if (!Array.isArray(legacyTransactions) || legacyTransactions.length === 0) {
            await setDoc(seededRef, {
                legacy_seeded: true,
                seeded_at: new Date().toISOString(),
                source: "empty",
            }, { merge: true });
            return false;
        }

        const batch = writeBatch(activeDb);
        for (const txn of legacyTransactions) {
            if (!txn?.id) continue;
            const txnRef = doc(activeDb, `users/${user.uid}/transactions`, txn.id);
            batch.set(txnRef, {
                ...txn,
                migrated_from: "legacy_public_json",
                migrated_at: new Date().toISOString(),
            });
        }
        batch.set(seededRef, {
            legacy_seeded: true,
            seeded_at: new Date().toISOString(),
            source: "existing_transactions.json",
            total_seeded: legacyTransactions.length,
        }, { merge: true });
        await batch.commit();
        return true;
    } catch (error) {
        console.warn("Legacy seed skipped:", error);
        return false;
    }
}

function getLocalTodayDateStr() {
    const now = new Date();
    const year = now.getFullYear();
    const month = String(now.getMonth() + 1).padStart(2, "0");
    const day = String(now.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
}

function assertNoFutureTransactionDates(txn) {
    if (!txn || typeof txn !== "object") return;
    const todayStr = getLocalTodayDateStr();
    if (txn.date_received && String(txn.date_received) > todayStr) {
        throw new Error(`Date received (${txn.date_received}) cannot be in the future.`);
    }
    if (txn.date_purchased && String(txn.date_purchased) > todayStr) {
        throw new Error(`Date purchased (${txn.date_purchased}) cannot be in the future.`);
    }
}

export async function saveUserTransaction(uid, txnData) {
    assertNoFutureTransactionDates(txnData);
    const activeDb = getDb();
    const effectiveUid = getEffectiveUid(uid);
    if (!activeDb) throw new Error("Firestore database not initialized");
    if (!effectiveUid) throw new Error("User not authenticated");
    await ensureUserDoc(effectiveUid);
    const txnRef = doc(collection(activeDb, `users/${effectiveUid}/transactions`));
    await setDoc(txnRef, {
        ...txnData,
        id: txnRef.id,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
    });
    return txnRef.id;
}

/**
 * Add a new transaction
 */
export async function addTransaction(uid, txn) {
    assertNoFutureTransactionDates(txn);
    const activeDb = getDb();
    const effectiveUid = getEffectiveUid(uid);
    if (!activeDb) throw new Error("Firestore database not initialized");
    if (!effectiveUid) throw new Error("User not authenticated");
    try {
        await ensureUserDoc(effectiveUid);
        const txnRef = doc(collection(activeDb, `users/${effectiveUid}/transactions`));
        await setDoc(txnRef, {
            ...txn,
            id: txnRef.id,
            created_at: new Date().toISOString(),
            updated_at: new Date().toISOString(),
        });
        return txnRef.id;
    } catch (error) {
        console.error("Error adding transaction:", error);
        throw error;
    }
}

/**
 * Update an existing transaction
 */
export async function updateTransaction(uid, txnId, updates) {
    assertNoFutureTransactionDates(updates);
    const activeDb = getDb();
    const effectiveUid = getEffectiveUid(uid);
    if (!activeDb) throw new Error("Firestore database not initialized");
    if (!effectiveUid) throw new Error("User not authenticated");
    try {
        const txnRef = doc(activeDb, `users/${effectiveUid}/transactions`, txnId);
        await updateDoc(txnRef, {
            ...updates,
            updated_at: new Date().toISOString(),
        });

        return txnId;
    } catch (error) {
        console.error("Error updating transaction:", error);
        throw error;
    }
}

/**
 * Delete a transaction
 */
export async function deleteTransaction(uid, txnId) {
    const activeDb = getDb();
    const effectiveUid = getEffectiveUid(uid);
    if (!activeDb) throw new Error("Firestore database not initialized");
    if (!effectiveUid) throw new Error("User not authenticated");
    try {
        const txnRef = doc(activeDb, `users/${effectiveUid}/transactions`, txnId);
        await deleteDoc(txnRef);

        return true;
    } catch (error) {
        console.error("Error deleting transaction:", error);
        throw error;
    }
}

/**
 * Get shared product metadata (via static prices from GitHub Pages)
 */
export async function getProductMapping(groupId, productId) {
    try {
        const response = await fetch("data/mappings.json?cb=" + Date.now());
        const staticMappings = response.ok ? await response.json() : [];
        const staticMatch = staticMappings.find((m) => 
            String(m.group_id) === String(groupId) && 
            String(m.product_id) === String(productId)
        );
        if (staticMatch) return staticMatch;

        const activeDb = getDb();
        if (activeDb) {
            const mappingRef = doc(activeDb, "product_mappings", `${groupId}_${productId}`);
            const mappingSnap = await getDoc(mappingRef);
            if (mappingSnap.exists()) return mappingSnap.data();
        }

        return null;
    } catch (error) {
        console.error("Error loading product mapping:", error);
        return null;
    }
}

export async function saveProductMapping(mapping) {
    const activeDb = getDb();
    if (!activeDb) return mapping;
    const cleanMapping = {
        ...mapping,
        name: deduplicatePhrase(mapping.name)
    };
    const mappingRef = doc(activeDb, "product_mappings", `${cleanMapping.group_id}_${cleanMapping.product_id}`);
    try {
        await setDoc(mappingRef, {
            ...cleanMapping,
            updated_at: new Date().toISOString(),
            created_at: new Date().toISOString(),
        }, { merge: true });
    } catch (error) {
        // Keep transaction flow working even if shared mapping writes are restricted.
        console.warn("Skipping shared mapping write:", error);
    }
    return cleanMapping;
}

/**
 * Get all products in mappings (for search autocomplete)
 */
export async function getAllProductMappings() {
    let staticMappings = [];
    try {
        const response = await fetch("data/mappings.json?cb=" + Date.now());
        staticMappings = response.ok ? await response.json() : [];
    } catch (error) {
        console.warn("Error loading static mappings:", error);
    }

    let firestoreMappings = [];
    const activeDb = getDb();
    if (activeDb) {
        try {
            const snapshot = await getDocs(query(collection(activeDb, "product_mappings")));
            firestoreMappings = snapshot.docs.map((docSnap) => ({ id: docSnap.id, ...docSnap.data() }));
        } catch (error) {
            // Reads may be restricted in stricter production rulesets.
            console.warn("Error loading Firestore mappings:", error);
        }
    }

    const byKey = new Map();
    for (const mapping of [...staticMappings, ...firestoreMappings]) {
        const key = `${String(mapping.group_id)}_${String(mapping.product_id)}`;
        if (!byKey.has(key)) {
            byKey.set(key, {
                ...mapping,
                name: deduplicatePhrase(mapping.name)
            });
        }
    }
    return Array.from(byKey.values());
}

function cleanPositivePriceMap(rawPrices) {
    const cleaned = {};
    for (const [dateStr, val] of Object.entries(rawPrices || {})) {
        if (!/^\d{4}-\d{2}-\d{2}$/.test(String(dateStr))) continue;
        const num = Number(val);
        if (Number.isFinite(num) && num > 0) {
            cleaned[String(dateStr)] = Math.round(num * 100) / 100;
        }
    }
    return cleaned;
}

function productPriceDocId(categoryId, groupId, productId) {
    const cid = parseInt(categoryId, 10);
    if (!Number.isFinite(cid) || cid <= 0) {
        throw new Error(`Invalid categoryId for product_prices: ${categoryId}`);
    }
    return `${cid}_${String(groupId)}_${String(productId)}`;
}

export async function getProductPrices(categoryId, groupId, productId) {
    const activeDb = getDb();
    if (!activeDb) return {};
    try {
        const ref = doc(activeDb, "product_prices", productPriceDocId(categoryId, groupId, productId));
        const snap = await getDoc(ref);
        if (!snap.exists()) return {};
        return cleanPositivePriceMap(snap.data()?.prices);
    } catch (error) {
        console.warn("Error loading Firestore product prices:", error);
        return {};
    }
}

export async function getAllProductPrices() {
    const activeDb = getDb();
    const map = new Map();
    if (!activeDb) return map;
    try {
        const snapshot = await getDocs(query(collection(activeDb, "product_prices")));
        for (const docSnap of snapshot.docs) {
            const data = docSnap.data() || {};
            if (data.categoryId == null || data.group_id == null || data.product_id == null) continue;
            const key = `${String(data.categoryId)}|${String(data.group_id)}|${String(data.product_id)}`;
            const cleaned = cleanPositivePriceMap(data.prices);
            if (Object.keys(cleaned).length > 0) {
                map.set(key, cleaned);
            }
        }
    } catch (error) {
        console.warn("Error loading Firestore product_prices collection:", error);
    }
    return map;
}

export async function saveProductPrices(categoryId, groupId, productId, newPrices) {
    const activeDb = getDb();
    const cleanedNew = cleanPositivePriceMap(newPrices);
    if (!activeDb || Object.keys(cleanedNew).length === 0) return cleanedNew;

    const cid = parseInt(categoryId, 10);
    const docId = productPriceDocId(cid, groupId, productId);
    const ref = doc(activeDb, "product_prices", docId);

    let merged = cleanedNew;
    try {
        const existingSnap = await getDoc(ref);
        if (existingSnap.exists()) {
            merged = {
                ...cleanPositivePriceMap(existingSnap.data()?.prices),
                ...cleanedNew,
            };
        }
        await setDoc(ref, {
            categoryId: cid,
            group_id: String(groupId),
            product_id: String(productId),
            prices: merged,
            updated_at: new Date().toISOString(),
        });
    } catch (error) {
        console.warn("Failed to cache product_prices in Firestore:", error);
    }
    return merged;
}

export async function fetchAndCachePrices(requests) {
    if (!Array.isArray(requests) || requests.length === 0) return {};
    const apiUrl = typeof window !== "undefined" ? window.TCGFirebase?.priceApiUrl : "";
    if (!apiUrl) {
        throw new Error("On-demand price API URL is not configured.");
    }
    const user = (typeof window !== "undefined")
        ? (window.TCGAuth?.getCurrentUser?.() || window.TCGFirebase?.auth?.currentUser)
        : null;
    if (!user || typeof user.getIdToken !== "function") {
        throw new Error("You must be signed in to fetch live price data.");
    }

    const idToken = await user.getIdToken();
    const response = await fetch(apiUrl, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            "Authorization": `Bearer ${idToken}`,
        },
        body: JSON.stringify({ requests }),
    });

    let payload = null;
    try {
        payload = await response.json();
    } catch (err) {
        payload = null;
    }

    if (!response.ok || !payload?.success) {
        throw new Error(
            payload?.error || `Price API returned HTTP ${response.status}. All required price retrievals must succeed without fail-safe fallback.`
        );
    }

    const pricesByKey = payload.prices || {};
    await Promise.all(
        Object.entries(pricesByKey).map(([key, priceMap]) => {
            const [cid, gid, pid] = key.split("|");
            return saveProductPrices(cid, gid, pid, priceMap);
        })
    );
    return pricesByKey;
}

window.TCGFirestore = {
    initDB,
    getDb,
    ensureLegacyDataSeeded,
    getUserTransactions,
    getTransactionById,
    hasUserTransactions,
    saveUserTransaction,
    addTransaction,
    updateTransaction,
    deleteTransaction,
    getAllProductMappings,
    getProductMapping,
    saveProductMapping,
    getProductPrices,
    getAllProductPrices,
    saveProductPrices,
    fetchAndCachePrices,
};
