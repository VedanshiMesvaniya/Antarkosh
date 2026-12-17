import { useEffect, useState } from 'react'
import { Check, ChevronDown, Loader2, Save, Users } from 'lucide-react'
import { toast } from 'sonner'
import {
  getDatabaseAccessApi,
  getUsersApi,
  updateDatabaseAccessApi,
} from '../services/api.js'

function sameUsers(a, b) {
  if (a.length !== b.length) return false
  const right = new Set(b)
  return a.every((user) => right.has(user))
}

// Administrators use this card to grant access to the selected database. Access
// takes effect immediately on the next request; re-syncing its schema is not needed.
export default function DatabaseAccessCard({ database }) {
  const [allUsers, setAllUsers] = useState([])
  const [allowedUsers, setAllowedUsers] = useState([])
  const [savedUsers, setSavedUsers] = useState([])
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [open, setOpen] = useState(false)

  useEffect(() => {
    if (!database?.id) return undefined
    let active = true

    Promise.all([getUsersApi(), getDatabaseAccessApi(database.id)])
      .then(([usersResponse, accessResponse]) => {
        if (!active) return
        const users = Array.isArray(usersResponse?.users) ? usersResponse.users : []
        const allowed = Array.isArray(accessResponse?.allowed_users) ? accessResponse.allowed_users : []
        setAllUsers(users)
        setAllowedUsers(allowed)
        setSavedUsers(allowed)
      })
      .catch((error) => {
        console.error('Failed to load database access:', error)
        if (active) toast.error('Could not load database access settings')
      })
      .finally(() => {
        if (active) setLoading(false)
      })

    return () => {
      active = false
    }
  }, [database?.id])

  const hasChanges = !sameUsers(allowedUsers, savedUsers)
  const sharedUsers = allowedUsers.filter((user) => allUsers.includes(user))

  const toggleUser = (username) => {
    setAllowedUsers((current) => (
      current.includes(username)
        ? current.filter((user) => user !== username)
        : [...current, username]
    ))
  }

  const save = async () => {
    if (!database?.id || saving) return
    setSaving(true)
    try {
      const saved = await updateDatabaseAccessApi(database.id, allowedUsers)
      const next = Array.isArray(saved?.allowed_users) ? saved.allowed_users : allowedUsers
      setAllowedUsers(next)
      setSavedUsers(next)
      toast.success(`Database access saved for ${next.length} user${next.length === 1 ? '' : 's'}`)
    } catch (error) {
      console.error('Failed to save database access:', error)
      toast.error(error.response?.data?.detail || 'Could not update database access')
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="settings-card database-access-card" aria-labelledby="database-access-title">
      <div className="database-access-card__header">
        <div>
          <div className="database-access-card__title-row">
            <Users size={18} className="database-access-card__icon" aria-hidden="true" />
            <h3 id="database-access-title" className="settings-card__title">Database access</h3>
            <code className="database-access-card__id">{database.id}</code>
          </div>
          <p className="database-access-card__description">
            Select who can choose this database and run queries against its already-synced schema.
          </p>
        </div>
        <div className="database-access-card__summary">
          <span className="database-access-card__count">
            {sharedUsers.length} of {allUsers.length} users
          </span>
          <button
            type="button"
            className="secondary-button database-access-card__toggle"
            aria-expanded={open}
            aria-controls={`database-access-${database.id}`}
            onClick={() => setOpen((current) => !current)}
          >
            <span>{open ? 'Hide access' : 'Manage access'}</span>
            <ChevronDown
              size={15}
              className={`database-access-card__chevron ${open ? 'database-access-card__chevron--open' : ''}`}
            />
          </button>
        </div>
      </div>

      {open ? (
        <div id={`database-access-${database.id}`} className="database-access-card__content">
          <div className="database-access-card__actions">
            <button
              type="button"
              className="secondary-button database-access-card__action"
              disabled={loading || saving || allUsers.length === 0 || sharedUsers.length === allUsers.length}
              onClick={() => setAllowedUsers([...allUsers])}
            >
              Select all
            </button>
            <button
              type="button"
              className="secondary-button database-access-card__action"
              disabled={loading || saving || sharedUsers.length === 0}
              onClick={() => setAllowedUsers([])}
            >
              Clear all
            </button>
            <button
              type="button"
              className="primary-button database-access-card__save"
              disabled={loading || saving || !hasChanges}
              onClick={save}
            >
              {saving ? <Loader2 size={14} className="spin" /> : hasChanges ? <Save size={14} /> : <Check size={14} />}
              <span>{saving ? 'Saving...' : hasChanges ? 'Save access' : 'Saved'}</span>
            </button>
          </div>

          {loading ? (
            <div className="database-access-card__loading"><Loader2 size={16} className="spin" /> Loading users...</div>
          ) : allUsers.length === 0 ? (
            <p className="database-access-card__empty">No non-admin accounts are available to assign.</p>
          ) : (
            <div className="database-access-grid">
              {allUsers.map((user) => {
                const checked = allowedUsers.includes(user)
                return (
                  <label key={user} className={`database-access-user ${checked ? 'database-access-user--granted' : ''}`}>
                    <input type="checkbox" checked={checked} disabled={saving} onChange={() => toggleUser(user)} />
                    <span className="database-access-user__avatar">{user.slice(0, 2).toUpperCase()}</span>
                    <span className="database-access-user__name">{user}</span>
                    <span className="database-access-user__status">{checked ? 'Access granted' : 'No access'}</span>
                  </label>
                )
              })}
            </div>
          )}
        </div>
      ) : null}
    </section>
  )
}
