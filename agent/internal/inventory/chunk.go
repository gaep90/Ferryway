package inventory

import (
	"crypto/rand"
	"encoding/hex"
	"fmt"

	"google.golang.org/protobuf/encoding/protowire"
	"google.golang.org/protobuf/proto"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// MaxChunkBytes is the largest encoded Inventory message (3 MiB, under the
// 4 MiB frame limit).
const MaxChunkBytes = 3 << 20

// headerSlack covers chunk_index and chunk_count, set after packing (two
// varint fields: at most 2 * (1 + 5) bytes).
const headerSlack = 16

// NewID returns a random identifier in UUID version 4 form.
func NewID() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	b[6] = b[6]&0x0f | 0x40
	b[8] = b[8]&0x3f | 0x80
	h := hex.EncodeToString(b[:])
	return h[0:8] + "-" + h[8:12] + "-" + h[12:16] + "-" + h[16:20] + "-" + h[20:32]
}

// Chunks splits an inventory into Inventory messages of at most maxBytes
// encoded bytes each (MaxChunkBytes when 0). Stacks, volumes, networks and
// images are spread across chunks in that order; host, warnings and the
// excluded count go in chunk 0. An item that alone exceeds the limit is an error.
func Chunks(res *Result, inventoryID, operationID string, maxBytes int) ([]*agentv1.Inventory, error) {
	if maxBytes <= 0 {
		maxBytes = MaxChunkBytes
	}
	newChunk := func(first bool) *agentv1.Inventory {
		c := &agentv1.Inventory{
			InventoryId:   inventoryID,
			TakenAtUnixMs: res.TakenAt.UnixMilli(),
			OperationId:   operationID,
		}
		if first {
			c.Host = res.Host
			c.ExcludedFerrywayContainers = res.Excluded
			c.Warnings = res.Warnings
		}
		return c
	}
	cur := newChunk(true)
	size := proto.Size(cur) + headerSlack
	if size > maxBytes {
		return nil, fmt.Errorf("inventory header of %d bytes exceeds the %d byte chunk limit", size, maxBytes)
	}
	chunks := []*agentv1.Inventory{cur}
	empty := true
	add := func(fieldNum protowire.Number, m proto.Message, appendTo func(*agentv1.Inventory)) error {
		n := proto.Size(m)
		item := protowire.SizeTag(fieldNum) + protowire.SizeBytes(n)
		if size+item > maxBytes && !empty {
			cur = newChunk(false)
			chunks = append(chunks, cur)
			size = proto.Size(cur) + headerSlack
			empty = true
		}
		if size+item > maxBytes {
			return fmt.Errorf("one inventory item of %d bytes exceeds the %d byte chunk limit", item, maxBytes)
		}
		appendTo(cur)
		size += item
		empty = false
		return nil
	}
	for _, s := range res.Stacks {
		if err := add(8, s, func(c *agentv1.Inventory) { c.Stacks = append(c.Stacks, s) }); err != nil {
			return nil, err
		}
	}
	for _, v := range res.Volumes {
		if err := add(9, v, func(c *agentv1.Inventory) { c.Volumes = append(c.Volumes, v) }); err != nil {
			return nil, err
		}
	}
	for _, n := range res.Networks {
		if err := add(10, n, func(c *agentv1.Inventory) { c.Networks = append(c.Networks, n) }); err != nil {
			return nil, err
		}
	}
	for _, im := range res.Images {
		if err := add(11, im, func(c *agentv1.Inventory) { c.Images = append(c.Images, im) }); err != nil {
			return nil, err
		}
	}
	for i, c := range chunks {
		c.ChunkIndex = uint32(i)
		c.ChunkCount = uint32(len(chunks))
	}
	return chunks, nil
}
