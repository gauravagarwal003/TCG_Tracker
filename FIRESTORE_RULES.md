# Firestore Security Rules

Use this as the canonical production ruleset for this personal tracker (`firestore.rules`).

Deploy via Firebase CLI:

```bash
npx -y firebase-tools@latest deploy --only firestore:rules --project tcg-tracker-b1fb3
```

Or copy from [`firestore.rules`](firestore.rules) into Firebase Console -> Firestore Database -> Rules -> Publish.

## Rule Summary

1. Only verified `gagarwal003@gmail.com` (`email_verified == true`) can read or write data.
2. The owner can only access their own `users/{uid}/...` subcollections (`transactions`, `holdings`, `meta`) with schema & size validation.
3. `product_mappings/{groupId_productId}` is readable and writable only by the verified owner with strict shape and document-ID validation.
4. `product_prices/{categoryId_groupId_productId}` stores on-demand fetched price maps (`YYYY-MM-DD -> price`) for newly added or backdated products, readable and writable only by the verified owner with strict shape and document-ID validation.
5. Everything else is denied by default.
