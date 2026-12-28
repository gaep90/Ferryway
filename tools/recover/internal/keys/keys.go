// Package keys parses the Ferryway master key and derives keys from it.
//
// It mirrors the central implementation (docs/dev/stage2-design.md, section "Keys"):
//
//   - master key: 32 bytes; text form is RFC 4648 base32 without padding, upper case, in
//     groups of 4 characters joined by "-". Parsing ignores case, white space and dashes and
//     accepts only the canonical encoding of exactly 32 bytes.
//   - derivation: HKDF-SHA256 (RFC 5869), no salt, 32 bytes, info = UTF-8 label.
//   - repository password: label "ferryway/v1/repo-password/<uuid-lowercase>", derived bytes
//     encoded as base64url without padding.
//   - catalog password (restic password of the catalog repositories): label
//     "ferryway/v1/catalog", same encoding.
//   - password of a Portainer configuration archive: label
//     "ferryway/v1/portainer-backup/<instance-uuid-lowercase>", same encoding.
//
// Errors never contain key material.
package keys

import (
	"crypto/hkdf"
	"crypto/sha256"
	"encoding/base32"
	"encoding/base64"
	"errors"
	"fmt"
	"strings"
	"unicode"
)

const (
	// MasterKeyBytes is the length of the master key.
	MasterKeyBytes = 32
	// DerivedKeyBytes is the length of every derived key.
	DerivedKeyBytes = 32

	// LabelDBSecrets is the HKDF label of the encrypted-columns key.
	LabelDBSecrets = "ferryway/v1/db-secrets"
	// LabelCatalog is the HKDF label of the catalog backup key.
	LabelCatalog = "ferryway/v1/catalog"
	// LabelRepoPasswordPrefix is the HKDF label prefix of repository passwords.
	LabelRepoPasswordPrefix = "ferryway/v1/repo-password/"
	// LabelPortainerBackupPrefix is the HKDF label prefix of the archive passwords.
	LabelPortainerBackupPrefix = "ferryway/v1/portainer-backup/"
)

// masterKeyChars is the length of the unpadded base32 text of a master key (ceil(256/5)).
const masterKeyChars = (MasterKeyBytes*8 + 4) / 5

var (
	// ErrMasterKey reports a master key text that is not valid. It never carries the key.
	ErrMasterKey = errors.New("invalid master key")
	// ErrRepositoryID reports a repository id that is not a UUID.
	ErrRepositoryID = errors.New("invalid repository id: expected a UUID such as 01890a5d-ac96-774b-bcce-b302099a8057")
	// ErrInstanceID reports a Portainer instance id that is not a UUID.
	ErrInstanceID = errors.New("invalid instance id: expected a UUID such as 01890a5d-ac96-774b-bcce-b302099a8057")
)

var b32 = base32.StdEncoding.WithPadding(base32.NoPadding)

// ParseMasterKey decodes the text form of a master key. Case, white space and dashes are
// ignored; the remaining text must be the canonical base32 encoding of exactly 32 bytes.
func ParseMasterKey(text string) ([]byte, error) {
	compact := strings.Map(func(r rune) rune {
		if r == '-' || unicode.IsSpace(r) {
			return -1
		}
		if 'a' <= r && r <= 'z' {
			return r - 'a' + 'A'
		}
		return r
	}, text)
	if len(compact) != masterKeyChars {
		return nil, wrap("wrong length")
	}
	key, err := b32.DecodeString(compact)
	if err != nil {
		return nil, wrap("invalid characters")
	}
	// Reject non-canonical text (non-zero trailing bits), like the central does.
	if len(key) != MasterKeyBytes || b32.EncodeToString(key) != compact {
		clear(key)
		return nil, wrap("not a valid encoding")
	}
	return key, nil
}

func wrap(reason string) error {
	return fmt.Errorf("%w: %s", ErrMasterKey, reason)
}

// Derive returns HKDF-SHA256(masterKey, salt = none, info = label), 32 bytes.
func Derive(masterKey []byte, label string) ([]byte, error) {
	if len(masterKey) != MasterKeyBytes {
		return nil, wrap("wrong master key length")
	}
	return hkdf.Key(sha256.New, masterKey, nil, label, DerivedKeyBytes)
}

// NormalizeRepositoryID checks that id is a UUID in the 8-4-4-4-12 hexadecimal form (any
// case) and returns it in lower case.
func NormalizeRepositoryID(id string) (string, error) {
	id = strings.ToLower(strings.TrimSpace(id))
	if len(id) != 36 {
		return "", ErrRepositoryID
	}
	for i, c := range id {
		switch i {
		case 8, 13, 18, 23:
			if c != '-' {
				return "", ErrRepositoryID
			}
		default:
			if (c < '0' || c > '9') && (c < 'a' || c > 'f') {
				return "", ErrRepositoryID
			}
		}
	}
	return id, nil
}

// RepoPasswordLabel returns the HKDF label of the restic password of a repository.
func RepoPasswordLabel(repositoryID string) (string, error) {
	id, err := NormalizeRepositoryID(repositoryID)
	if err != nil {
		return "", err
	}
	return LabelRepoPasswordPrefix + id, nil
}

// RepositoryPassword returns the restic password of a repository: the derived bytes encoded
// as base64url without padding.
func RepositoryPassword(masterKey []byte, repositoryID string) (string, error) {
	label, err := RepoPasswordLabel(repositoryID)
	if err != nil {
		return "", err
	}
	return password(masterKey, label)
}

// PortainerBackupPassword returns the password of the configuration archives of a Portainer
// instance, as Portainer asks for it when an archive is restored.
func PortainerBackupPassword(masterKey []byte, instanceID string) (string, error) {
	id, err := NormalizeRepositoryID(instanceID)
	if err != nil {
		return "", ErrInstanceID
	}
	return password(masterKey, LabelPortainerBackupPrefix+id)
}

// password returns the bytes derived for label, encoded as base64url without padding.
func password(masterKey []byte, label string) (string, error) {
	raw, err := Derive(masterKey, label)
	if err != nil {
		return "", err
	}
	defer clear(raw)
	return base64.RawURLEncoding.EncodeToString(raw), nil
}

// CatalogPassword returns the restic password of the catalog repositories (the folder
// "catalog" under the Ferryway root of every destination): the catalog key encoded as
// base64url without padding.
func CatalogPassword(masterKey []byte) (string, error) {
	return password(masterKey, LabelCatalog)
}
