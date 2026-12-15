package vault

import (
	"encoding/hex"
	"errors"
	"path/filepath"
	"strings"
	"testing"
)

// pythonBlob was produced by src/vault.py (vault.encrypt) for plaintext
//
//	{"version":1,"sites":{"ACME_COM":{"email":"you@example.com","password":"s3cr3t-pw",...,"verified":true}}}
//
// under passphrase "correct horse battery staple". Decrypting it here proves the
// Go port is wire-compatible with the Python vault.
const pythonBlobHex = "4a425641554c54311e3502b13ae846b91f37152b6c94796a7c998f0add608e78e9fecb0c875c8044b9c205018fdc2828296af18789ed3fa5bc4577923d02fc1b2c0eede6c4188e7aa0742ac8c5fe3a5c878b44f44cf97de441461100c3205fe471295f6926f8c1efd4357ec689aaba4257a8d488ea5bd8328e8a4d501f2e744d2723ee1da7071bf1da3ec8f22a2bd11f1053a2dc622485ad19357839a28066365511e645a0770ef7d3646041310d08abb8cc1261e5da91c54c63435522ff8cff24393c96acf854c5bb0e5c318dcfa4bcf6e21d5da39d94caa4e42a969a5badeb3758bdbf88d459acb3995c4c671ae7f6dd64"

const pythonPass = "correct horse battery staple"

func TestDecryptPythonBlob_CrossCompat(t *testing.T) {
	blob, _ := hex.DecodeString(pythonBlobHex)
	plain, err := Decrypt(blob, pythonPass)
	if err != nil {
		t.Fatalf("Go could not decrypt a Python-written vault: %v", err)
	}
	for _, want := range []string{`"email":"you@example.com"`, `"password":"s3cr3t-pw"`, `"ACME_COM"`} {
		if !strings.Contains(strings.ReplaceAll(string(plain), " ", ""), strings.ReplaceAll(want, " ", "")) {
			t.Fatalf("decrypted plaintext missing %q; got: %s", want, plain)
		}
	}
	// Wrong passphrase on the same blob must fail closed.
	if _, err := Decrypt(blob, "nope"); !errors.Is(err, ErrVault) {
		t.Fatalf("wrong passphrase should fail with ErrVault, got %v", err)
	}
}

func TestEncryptDecryptRoundTrip(t *testing.T) {
	msg := []byte("the quick brown fox jumps over the lazy dog")
	blob, err := Encrypt(msg, "pw")
	if err != nil {
		t.Fatal(err)
	}
	got, err := Decrypt(blob, "pw")
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != string(msg) {
		t.Fatalf("round-trip mismatch: %q", got)
	}
	// Two encryptions of the same plaintext differ (random salt+nonce).
	blob2, _ := Encrypt(msg, "pw")
	if string(blob) == string(blob2) {
		t.Fatal("ciphertexts should differ across calls")
	}
}

func TestTamperFailsClosed(t *testing.T) {
	blob, _ := Encrypt([]byte("secret"), "pw")
	blob[len(blob)-1] ^= 0xFF // flip a tag bit
	if _, err := Decrypt(blob, "pw"); !errors.Is(err, ErrVault) {
		t.Fatalf("tampered blob should fail, got %v", err)
	}
	if _, err := Decrypt([]byte("too short"), "pw"); !errors.Is(err, ErrVault) {
		t.Fatal("short/non-vault blob should fail")
	}
}

func TestVaultLifecycle(t *testing.T) {
	path := filepath.Join(t.TempDir(), "vault.enc")
	v, err := Create(path, "master")
	if err != nil {
		t.Fatal(err)
	}
	if err := v.Set("acme.com", "you@example.com", "pw1", "manual", false); err != nil {
		t.Fatal(err)
	}
	if err := v.Save(); err != nil {
		t.Fatal(err)
	}

	// Reopen from disk with the right passphrase.
	v2, err := Open(path, "master")
	if err != nil {
		t.Fatalf("reopen: %v", err)
	}
	email, pw, ok := v2.Credentials("acme.com") // case-insensitive lookup
	if !ok || email != "you@example.com" || pw != "pw1" {
		t.Fatalf("credentials round-trip: %q %q %v", email, pw, ok)
	}
	// Site keys are stored upper-cased.
	if got := v2.Sites(); len(got) != 1 || got[0] != "ACME.COM" {
		t.Fatalf("sites: %v", got)
	}
	// Describe never leaks the password.
	for _, row := range v2.Describe() {
		if _, bad := row["password"]; bad {
			t.Fatal("describe must not contain passwords")
		}
	}
	// MarkVerified persists.
	if ok, _ := v2.MarkVerified("acme.com"); !ok {
		t.Fatal("mark_verified should return true")
	}
	v3, _ := Open(path, "master")
	if e, _ := v3.Get("acme.com"); !e.Verified {
		t.Fatal("verified flag should persist across save/open")
	}
	// Wrong passphrase cannot open.
	if _, err := Open(path, "wrong"); !errors.Is(err, ErrVault) {
		t.Fatalf("wrong passphrase open should fail, got %v", err)
	}
}

func TestGeneratePassword(t *testing.T) {
	for i := 0; i < 50; i++ {
		pw := GeneratePassword(8) // below floor -> bumped to 12
		if len(pw) < 12 {
			t.Fatalf("password too short: %q", pw)
		}
		var lower, upper, digit, sym bool
		for _, c := range pw {
			switch {
			case c >= 'a' && c <= 'z':
				lower = true
			case c >= 'A' && c <= 'Z':
				upper = true
			case c >= '0' && c <= '9':
				digit = true
			case strings.ContainsRune(symbols, c):
				sym = true
			}
		}
		if !(lower && upper && digit && sym) {
			t.Fatalf("password missing a class: %q", pw)
		}
	}
}
