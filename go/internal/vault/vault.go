// Package vault is an encrypted local secret vault (Stage 4a), a faithful,
// wire-compatible Go port of src/vault.py. A vault file written by either
// implementation can be opened by the other.
//
// Crypto:
//   - Key derivation: scrypt(passphrase, salt, N=2^15, r=8, p=1) -> 64 bytes,
//     split into a 32-byte encryption key and a 32-byte MAC key.
//   - Confidentiality: an HMAC-SHA256 counter-mode keystream XORed with the
//     plaintext (no block cipher needed; we build a PRF stream).
//   - Integrity: ENCRYPT-THEN-MAC. HMAC-SHA256 over magic||salt||nonce||ct,
//     verified in constant time BEFORE decrypting, so a wrong passphrase or any
//     tampering fails closed.
//
// File layout: MAGIC(8) || salt(16) || nonce(16) || ciphertext(n) || tag(32).
package vault

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"time"

	"golang.org/x/crypto/scrypt"
)

var magic = []byte("JBVAULT1")

const (
	scryptN  = 1 << 15
	scryptR  = 8
	scryptP  = 1
	dkLen    = 64
	saltLen  = 16
	nonceLen = 16
	tagLen   = 32
)

// ErrVault is returned when a vault cannot be opened (wrong passphrase or a
// corrupted/tampered file).
var ErrVault = errors.New("vault")

func vaultErr(msg string) error { return fmt.Errorf("%w: %s", ErrVault, msg) }

func derive(passphrase string, salt []byte) (encKey, macKey []byte, err error) {
	full, err := scrypt.Key([]byte(passphrase), salt, scryptN, scryptR, scryptP, dkLen)
	if err != nil {
		return nil, nil, err
	}
	return full[:32], full[32:], nil
}

func keystream(encKey, nonce []byte, n int) []byte {
	out := make([]byte, 0, n+sha256.Size)
	var counter uint64
	buf := make([]byte, len(nonce)+8)
	copy(buf, nonce)
	for len(out) < n {
		binary.BigEndian.PutUint64(buf[len(nonce):], counter)
		h := hmac.New(sha256.New, encKey)
		h.Write(buf)
		out = h.Sum(out)
		counter++
	}
	return out[:n]
}

func xorBytes(data, stream []byte) []byte {
	out := make([]byte, len(data))
	for i := range data {
		out[i] = data[i] ^ stream[i]
	}
	return out
}

// Encrypt seals plaintext under passphrase, producing a vault blob.
func Encrypt(plaintext []byte, passphrase string) ([]byte, error) {
	salt := make([]byte, saltLen)
	nonce := make([]byte, nonceLen)
	if _, err := rand.Read(salt); err != nil {
		return nil, err
	}
	if _, err := rand.Read(nonce); err != nil {
		return nil, err
	}
	encKey, macKey, err := derive(passphrase, salt)
	if err != nil {
		return nil, err
	}
	ciphertext := xorBytes(plaintext, keystream(encKey, nonce, len(plaintext)))
	mac := hmac.New(sha256.New, macKey)
	mac.Write(magic)
	mac.Write(salt)
	mac.Write(nonce)
	mac.Write(ciphertext)
	tag := mac.Sum(nil)

	blob := make([]byte, 0, len(magic)+saltLen+nonceLen+len(ciphertext)+tagLen)
	blob = append(blob, magic...)
	blob = append(blob, salt...)
	blob = append(blob, nonce...)
	blob = append(blob, ciphertext...)
	blob = append(blob, tag...)
	return blob, nil
}

// Decrypt verifies and opens a vault blob. It fails closed on a wrong passphrase
// or any tampering.
func Decrypt(blob []byte, passphrase string) ([]byte, error) {
	head := len(magic) + saltLen + nonceLen
	if len(blob) < head+tagLen || !hmac.Equal(blob[:len(magic)], magic) {
		return nil, vaultErr("not a vault file (bad header)")
	}
	salt := blob[len(magic) : len(magic)+saltLen]
	nonce := blob[len(magic)+saltLen : head]
	ciphertext := blob[head : len(blob)-tagLen]
	tag := blob[len(blob)-tagLen:]
	encKey, macKey, err := derive(passphrase, salt)
	if err != nil {
		return nil, err
	}
	mac := hmac.New(sha256.New, macKey)
	mac.Write(magic)
	mac.Write(salt)
	mac.Write(nonce)
	mac.Write(ciphertext)
	expected := mac.Sum(nil)
	if subtle.ConstantTimeCompare(tag, expected) != 1 {
		return nil, vaultErr("wrong passphrase or corrupted vault")
	}
	return xorBytes(ciphertext, keystream(encKey, nonce, len(ciphertext))), nil
}

// --- password generation ---

const symbols = "!@#$%^&*-_=+"

func randInt(n int) int {
	b := make([]byte, 4)
	_, _ = rand.Read(b)
	return int(binary.BigEndian.Uint32(b) % uint32(n))
}

// GeneratePassword returns a strong random password (>= 12 chars) with at least
// one lower, upper, digit and symbol. Code-made, never AI-made.
func GeneratePassword(length int) string {
	if length < 12 {
		length = 12
	}
	const lower = "abcdefghijklmnopqrstuvwxyz"
	const upper = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
	const digits = "0123456789"
	alphabet := lower + upper + digits + symbols
	has := func(pw []byte, set string) bool {
		for _, c := range pw {
			for i := 0; i < len(set); i++ {
				if byte(c) == set[i] {
					return true
				}
			}
		}
		return false
	}
	for {
		pw := make([]byte, length)
		for i := range pw {
			pw[i] = alphabet[randInt(len(alphabet))]
		}
		if has(pw, lower) && has(pw, upper) && has(pw, digits) && has(pw, symbols) {
			return string(pw)
		}
	}
}

// --- the vault ---

// Entry is one stored credential. Passwords are present in memory only.
type Entry struct {
	Email    string `json:"email"`
	Password string `json:"password"`
	Source   string `json:"source"`
	Created  string `json:"created"`
	Verified bool   `json:"verified"`
}

type vaultData struct {
	Version int              `json:"version"`
	Sites   map[string]Entry `json:"sites"`
}

// Vault is an opened, in-memory vault. Call Save to persist changes.
type Vault struct {
	Path       string
	data       vaultData
	passphrase string
}

func nowISO() string { return time.Now().UTC().Format(time.RFC3339) }

// Create makes a fresh empty vault and saves it to disk immediately.
func Create(path, passphrase string) (*Vault, error) {
	if passphrase == "" {
		return nil, vaultErr("empty passphrase not allowed")
	}
	v := &Vault{Path: path, passphrase: passphrase,
		data: vaultData{Version: 1, Sites: map[string]Entry{}}}
	if err := v.Save(); err != nil {
		return nil, err
	}
	return v, nil
}

// Open reads and decrypts a vault file.
func Open(path, passphrase string) (*Vault, error) {
	blob, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, vaultErr(fmt.Sprintf("no vault at %s — run `vault init` first", path))
		}
		return nil, err
	}
	plaintext, err := Decrypt(blob, passphrase)
	if err != nil {
		return nil, err
	}
	var data vaultData
	if err := json.Unmarshal(plaintext, &data); err != nil {
		return nil, vaultErr("vault decrypted but content is unreadable")
	}
	if data.Sites == nil {
		return nil, vaultErr("vault content has an unexpected shape")
	}
	return &Vault{Path: path, data: data, passphrase: passphrase}, nil
}

// Save encrypts and atomically writes the vault (mode 0600).
func (v *Vault) Save() error {
	plaintext, err := json.Marshal(v.data)
	if err != nil {
		return err
	}
	blob, err := Encrypt(plaintext, v.passphrase)
	if err != nil {
		return err
	}
	tmp := v.Path + ".tmp"
	_ = os.Remove(tmp)
	if err := os.WriteFile(tmp, blob, 0o600); err != nil {
		return err
	}
	if err := os.Rename(tmp, v.Path); err != nil {
		return err
	}
	_ = os.Chmod(v.Path, 0o600)
	// Best-effort directory fsync so the rename survives a crash.
	if d, err := os.Open(filepath.Dir(v.Path)); err == nil {
		_ = d.Sync()
		_ = d.Close()
	}
	return nil
}

func up(site string) string { return toUpper(site) }

func toUpper(s string) string {
	b := []byte(s)
	for i, c := range b {
		if c >= 'a' && c <= 'z' {
			b[i] = c - 32
		}
	}
	return string(b)
}

// Get returns the stored entry for a site key, or (zero, false).
func (v *Vault) Get(site string) (Entry, bool) {
	e, ok := v.data.Sites[up(site)]
	return e, ok
}

// Credentials returns (email, password, ok) for a site, ok=false if absent/incomplete.
func (v *Vault) Credentials(site string) (string, string, bool) {
	e, ok := v.Get(site)
	if !ok || e.Email == "" || e.Password == "" {
		return "", "", false
	}
	return e.Email, e.Password, true
}

// Set stores or replaces a site credential (does not auto-save).
func (v *Vault) Set(site, email, password, source string, verified bool) error {
	if site == "" || email == "" || password == "" {
		return vaultErr("site, email and password are all required")
	}
	if source == "" {
		source = "manual"
	}
	v.data.Sites[up(site)] = Entry{
		Email: email, Password: password, Source: source,
		Created: nowISO(), Verified: verified,
	}
	return nil
}

// MarkVerified flips a stored entry's verified flag to true and persists.
// No-op (false) if the site is absent.
func (v *Vault) MarkVerified(site string) (bool, error) {
	e, ok := v.data.Sites[up(site)]
	if !ok {
		return false, nil
	}
	e.Verified = true
	v.data.Sites[up(site)] = e
	if err := v.Save(); err != nil {
		return false, err
	}
	return true, nil
}

// Remove deletes a site entry, returning whether one was present (does not save).
func (v *Vault) Remove(site string) bool {
	k := up(site)
	if _, ok := v.data.Sites[k]; !ok {
		return false
	}
	delete(v.data.Sites, k)
	return true
}

// Sites returns the sorted site keys (never passwords).
func (v *Vault) Sites() []string {
	out := make([]string, 0, len(v.data.Sites))
	for k := range v.data.Sites {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

// Describe returns a non-secret listing: site, email, source, created. No passwords.
func (v *Vault) Describe() []map[string]string {
	out := make([]map[string]string, 0, len(v.data.Sites))
	for _, site := range v.Sites() {
		e := v.data.Sites[site]
		out = append(out, map[string]string{
			"site": site, "email": e.Email, "source": e.Source, "created": e.Created,
		})
	}
	return out
}
