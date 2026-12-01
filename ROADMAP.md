# Roadmap

Ideas and planned improvements. Suggestions are welcome in the issues.

## A standalone app (next)

- [ ] **Installable Windows app** (.exe) replacing the Python collector: sign in
      with your Apple ID and 2FA code in a window, choose lists and tabs, see the
      sync status in the system tray. No Python, no terminal.
- [ ] **Show reminders without Windhawk** - a flyout opened from the tray icon,
      styled like the notification center, and a board for the Windows Widgets
      panel. The Windhawk mod stays as the option that places the card *inside*
      the notification center, reading the same data.
- [ ] Let the user pick which of these "widgets" to use.

## Interacting with reminders

- [ ] **Open a reminder's details when clicking it** - notes, due date and time,
      list, flags, subtasks - instead of opening icloud.com.
- [ ] **Mark as completed** - click the circle next to a reminder to complete
      it, like in the Reminders app.
- [ ] **Create, edit and delete reminders** from the card.

The mod only reads a local file today and never talks to the network. Writing
back to iCloud will go through the collector (pyicloud already supports
creating, updating and deleting reminders), with the mod sending requests to it
locally.

## Settings

- [ ] **Better tab settings** - pick tabs from your actual iCloud lists instead
      of typing their names, toggle smart lists on and off, and reorder tabs by
      dragging.

## Maybe later

- [ ] Order of the lists as in the Reminders app's home screen (stored by Apple
      in a mergeable, undocumented format).
