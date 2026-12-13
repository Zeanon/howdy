#pragma once

#include <gtk/gtk.h>

namespace gtkui {

// Keeps the text of a password field in memory that is locked, so that it is not swapped out, and
// that is wiped when the text is deleted. gtk_entry_get_text points into it: comparing and sending
// the text needs no copy. GTK itself can have copies of what was typed or pasted.
void use_secret_buffer(GtkEntry* entry);

} // namespace gtkui
