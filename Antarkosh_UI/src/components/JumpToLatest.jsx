import clsx from 'clsx'
import { ArrowDown } from 'lucide-react'

/**
 * Floating circular action button positioned above the composer that returns
 * the user to the bottom of the conversation, or shows a subtle three-dot
 * pulse while an assistant response is actively streaming below the viewport.
 */
export default function JumpToLatest({ visible = false, isGenerating = false, onClick }) {
  const label = isGenerating ? 'Jump to latest response' : 'Jump to latest'

  return (
    <button
      type="button"
      className={clsx(
        'jump-latest',
        visible && 'jump-latest--visible',
        isGenerating && 'jump-latest--generating',
      )}
      onClick={(event) => {
        if (document.activeElement === event.currentTarget) {
          event.currentTarget.blur()
        }
        onClick?.(event)
      }}
      tabIndex={visible ? 0 : -1}
      aria-hidden={!visible}
      aria-label={label}
      title={label}
    >
      {isGenerating ? (
        <span className="jump-latest__dots" aria-hidden="true">
          <span className="jump-latest__dot" />
          <span className="jump-latest__dot" />
          <span className="jump-latest__dot" />
        </span>
      ) : (
        <ArrowDown size={16} strokeWidth={2.2} aria-hidden="true" />
      )}
    </button>
  )
}
