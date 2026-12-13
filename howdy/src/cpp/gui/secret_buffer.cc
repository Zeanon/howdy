#include "secret_buffer.hh"

#include <cstring>

#include "secret_pipe.hh"

namespace gtkui {

namespace {

struct SecretBuffer {
	GtkEntryBuffer parent;
	howdy::LockedPage* page;
	// The one of the page, nullptr without memory
	char* text;
	gsize bytes;
	guint characters;
};

struct SecretBufferClass {
	GtkEntryBufferClass parent;
};

// What the macro of GLib expands to is not ours to change
// NOLINTNEXTLINE(modernize-type-traits,performance-no-int-to-ptr)
G_DEFINE_TYPE(SecretBuffer, secret_buffer, GTK_TYPE_ENTRY_BUFFER)

SecretBuffer* self_of(gpointer object) {
	return reinterpret_cast<SecretBuffer*>(object);
}

const gchar* get_text(GtkEntryBuffer* buffer, gsize* n_bytes) {
	SecretBuffer* self = self_of(buffer);
	if (n_bytes != nullptr) {
		*n_bytes = self->bytes;
	}
	return self->text != nullptr ? self->text : "";
}

guint get_length(GtkEntryBuffer* buffer) {
	return self_of(buffer)->characters;
}

// GTK has limited the position to the length
guint insert_text(GtkEntryBuffer* buffer, guint position, const gchar* chars, guint n_chars) {
	SecretBuffer* self = self_of(buffer);
	const auto added = static_cast<gsize>(g_utf8_offset_to_pointer(chars, n_chars) - chars);
	// All of it or nothing: never a shortened password. Room for the null byte.
	if (self->text == nullptr || added >= howdy::LockedPage::SIZE - self->bytes) {
		return 0;
	}
	char* at = g_utf8_offset_to_pointer(self->text, position);
	std::memmove(at + added, at, self->bytes - static_cast<gsize>(at - self->text) + 1);
	std::memcpy(at, chars, added);
	self->bytes += added;
	self->characters += n_chars;
	gtk_entry_buffer_emit_inserted_text(buffer, position, chars, n_chars);
	return n_chars;
}

// GTK has limited the range to the text
guint delete_text(GtkEntryBuffer* buffer, guint position, guint n_chars) {
	SecretBuffer* self = self_of(buffer);
	if (self->text == nullptr || n_chars == 0) {
		return 0;
	}
	char* start = g_utf8_offset_to_pointer(self->text, position);
	const char* end = g_utf8_offset_to_pointer(start, n_chars);
	const auto removed = static_cast<gsize>(end - start);
	std::memmove(start, end, self->bytes - static_cast<gsize>(end - self->text) + 1);
	self->bytes -= removed;
	self->characters -= n_chars;
	explicit_bzero(self->text + self->bytes, removed);
	gtk_entry_buffer_emit_deleted_text(buffer, position, n_chars);
	return n_chars;
}

void finalize(GObject* object) {
	SecretBuffer* self = self_of(object);
	delete self->page; // NOLINT(cppcoreguidelines-owning-memory)
	self->page = nullptr;
	self->text = nullptr;
	G_OBJECT_CLASS(secret_buffer_parent_class)->finalize(object);
}

void secret_buffer_init(SecretBuffer* self) {
	self->page = new howdy::LockedPage(); // NOLINT(cppcoreguidelines-owning-memory)
	self->text = self->page->data();
	// Without the memory the field stays empty, without the lock it works all the same
	if (self->text == nullptr) {
		g_warning("No memory for a password field");
	} else if (!self->page->locked()) {
		g_warning("The memory of a password field could not be locked");
	}
}

void secret_buffer_class_init(SecretBufferClass* klass) {
	G_OBJECT_CLASS(klass)->finalize = finalize;
	GtkEntryBufferClass* buffer_class = GTK_ENTRY_BUFFER_CLASS(klass);
	buffer_class->get_text = get_text;
	buffer_class->get_length = get_length;
	buffer_class->insert_text = insert_text;
	buffer_class->delete_text = delete_text;
}

} // namespace

void use_secret_buffer(GtkEntry* entry) {
	auto* buffer = GTK_ENTRY_BUFFER(g_object_new(secret_buffer_get_type(), nullptr));
	gtk_entry_set_buffer(entry, buffer);
	g_object_unref(buffer);
}

} // namespace gtkui
