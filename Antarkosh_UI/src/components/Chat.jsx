import { AnimatePresence, motion } from 'framer-motion'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useAppStore } from '../store/store.js'
import InputBox from './InputBox.jsx'
import JumpToLatest from './JumpToLatest.jsx'
import Loader from './Loader.jsx'
import Message from './Message.jsx'
import ModeSelector from './ModeSelector.jsx'
import ProviderStatus from './ProviderStatus.jsx'

const BOTTOM_THRESHOLD_PX = 40
const RE_ENABLE_FOLLOW_PX = 16
const JUMP_SETTLE_TIMEOUT_MS = 550

// The Supported Formats starter card doesn't need a real DB/document search —
// this fixed answer is used instead when the user sends this exact question.
const FORMATS_QUESTION = 'What file formats can I upload?'
const FORMATS_ANSWER =
  'I can read and search across these file formats: PDF, DOCX, PPTX, Excel, CSV, MD, TXT.'

export default function Chat() {
  const activeChatId = useAppStore((state) => state.activeChatId)
  const messagesByChatId = useAppStore((state) => state.messagesByChatId)
  const draftsByChatId = useAppStore((state) => state.draftsByChatId)
  const setDraft = useAppStore((state) => state.setDraft)
  const sendPrompt = useAppStore((state) => state.sendPrompt)
  const sendCannedPrompt = useAppStore((state) => state.sendCannedPrompt)
  const stopGeneration = useAppStore((state) => state.stopGeneration)
  const activeRequest = useAppStore((state) => state.activeRequest)
  const loading = useAppStore((state) => state.loading)
  const value = draftsByChatId[activeChatId || '__pending__'] || ''
  const inputRef = useRef(null)
  const bottomRef = useRef(null)
  const contentInnerRef = useRef(null)
  const composerRef = useRef(null)
  const scrollContainerRef = useRef(null)
  const autoScrollEnabledRef = useRef(true)
  const isProgrammaticJumpRef = useRef(false)
  const lastScrollTopRef = useRef(0)
  const lastScrollHeightRef = useRef(0)
  const lastUpwardInputAtRef = useRef(0)
  const touchStartYRef = useRef(null)
  const jumpTimerRef = useRef(null)
  const prevChatIdRef = useRef(activeChatId)
  const prevMessageCountRef = useRef(0)
  const prevRequestIdRef = useRef(null)
  const [cooldown, setCooldown] = useState(0)
  const [isNearBottom, setIsNearBottom] = useState(true)
  const [hasContentBelow, setHasContentBelow] = useState(false)
  const [autoScrollEnabled, setAutoScrollEnabled] = useState(true)
  const [isJumping, setIsJumping] = useState(false)

  const messages = useMemo(
    () => messagesByChatId[activeChatId] || [],
    [activeChatId, messagesByChatId],
  )
  const lastMessageId = messages[messages.length - 1]?.id
  const activeRequestForChat = activeRequest && activeRequest.chatId === activeChatId ? activeRequest : null
  const activeRequestId = activeRequestForChat?.id ?? null
  const activePlaceholderId = activeRequestForChat?.placeholderId ?? null
  const activeAssistantIndex = useMemo(() => {
    if (activePlaceholderId) {
      const matchIndex = messages.findIndex((entry) => entry.id === activePlaceholderId)
      if (matchIndex >= 0) return matchIndex
    }
    return messages.findLastIndex(
      (entry) => entry.role === 'assistant' && (entry.status === 'loading' || entry.status === 'streaming'),
    )
  }, [activePlaceholderId, messages])
  const activeAssistantMessage = activeAssistantIndex >= 0 ? messages[activeAssistantIndex] : null
  const isGenerating = Boolean(activeRequestForChat || activeAssistantMessage)
  const prevGeneratingRef = useRef(isGenerating)

  useEffect(() => {
    if (prevGeneratingRef.current && !isGenerating) {
      setCooldown(3)
    }
    prevGeneratingRef.current = isGenerating
  }, [isGenerating])

  useEffect(() => {
    if (cooldown <= 0) return undefined
    const timer = window.setTimeout(() => {
      setCooldown((prev) => Math.max(0, prev - 1))
    }, 1000)
    return () => window.clearTimeout(timer)
  }, [cooldown])

  const handleStarterDraft = (prompt) => {
    setDraft(activeChatId, prompt)
    inputRef.current?.focus()
  }

  useEffect(() => {
    inputRef.current?.focus()
  }, [activeChatId])

  const clearJumpTimer = useCallback(() => {
    if (jumpTimerRef.current !== null) {
      window.clearTimeout(jumpTimerRef.current)
      jumpTimerRef.current = null
    }
  }, [])

  const enableAutoFollow = useCallback(() => {
    if (!autoScrollEnabledRef.current) {
      autoScrollEnabledRef.current = true
      setAutoScrollEnabled(true)
    }
  }, [])

  const disableAutoFollow = useCallback(() => {
    lastUpwardInputAtRef.current = performance.now()
    isProgrammaticJumpRef.current = false
    setIsJumping(false)
    clearJumpTimer()
    if (autoScrollEnabledRef.current) {
      autoScrollEnabledRef.current = false
      setAutoScrollEnabled(false)
    }
  }, [clearJumpTimer])

  const syncScrollState = useCallback(() => {
    const container = scrollContainerRef.current || document.querySelector('.main-scroll')
    if (!container) return

    const maxScrollTop = Math.max(0, container.scrollHeight - container.clientHeight)
    const distanceFromBottom = Math.max(0, maxScrollTop - container.scrollTop)
    const nearBottom = distanceFromBottom <= BOTTOM_THRESHOLD_PX
    const contentBelow = maxScrollTop > 0 && !nearBottom

    setIsNearBottom((prev) => (prev === nearBottom ? prev : nearBottom))
    setHasContentBelow((prev) => (prev === contentBelow ? prev : contentBelow))
    lastScrollTopRef.current = container.scrollTop
    lastScrollHeightRef.current = container.scrollHeight
  }, [])

  const getLatestScrollTarget = useCallback((container) => {
    // Scroll to the active generating assistant response when it sits above
    // older trailing items, or to the end of the message stream.
    const inner = contentInnerRef.current
    if (activeAssistantIndex >= 0 && activeAssistantIndex < messages.length - 1 && inner) {
      const targetNode = inner.children[activeAssistantIndex]
      if (targetNode instanceof HTMLElement) {
        const containerRect = container.getBoundingClientRect()
        const targetRect = targetNode.getBoundingClientRect()
        const composerHeight = composerRef.current?.offsetHeight || 0
        const desiredBottom = containerRect.bottom - composerHeight - 24
        return Math.max(0, container.scrollTop + (targetRect.bottom - desiredBottom))
      }
    }
    return container.scrollHeight
  }, [activeAssistantIndex, messages.length])

  const scrollToLatest = useCallback(
    ({ smooth = true } = {}) => {
      const container = scrollContainerRef.current || document.querySelector('.main-scroll')
      if (!container) return

      enableAutoFollow()
      clearJumpTimer()

      const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches
      const targetTop = getLatestScrollTarget(container)
      const maxScrollTop = Math.max(0, container.scrollHeight - container.clientHeight)
      const clampedTarget = Math.min(targetTop, maxScrollTop)

      if (Math.abs(container.scrollTop - clampedTarget) <= 2) {
        isProgrammaticJumpRef.current = false
        setIsJumping(false)
        syncScrollState()
        return
      }

      if (!smooth || reduceMotion) {
        isProgrammaticJumpRef.current = false
        setIsJumping(false)
        container.scrollTo({ top: targetTop, behavior: 'auto' })
        syncScrollState()
        return
      }

      isProgrammaticJumpRef.current = true
      setIsJumping(true)
      container.scrollTo({
        top: targetTop,
        behavior: 'smooth',
      })

      jumpTimerRef.current = window.setTimeout(() => {
        jumpTimerRef.current = null
        if (!isProgrammaticJumpRef.current) return
        isProgrammaticJumpRef.current = false
        setIsJumping(false)
        if (autoScrollEnabledRef.current && scrollContainerRef.current) {
          scrollContainerRef.current.scrollTo({
            top: getLatestScrollTarget(scrollContainerRef.current),
            behavior: 'auto',
          })
        }
        syncScrollState()
      }, JUMP_SETTLE_TIMEOUT_MS)
    },
    [clearJumpTimer, enableAutoFollow, getLatestScrollTarget, syncScrollState],
  )

  useEffect(() => {
    const container = document.querySelector('.main-scroll')
    const contentInner = contentInnerRef.current
    if (!container || !contentInner) return undefined
    scrollContainerRef.current = container
    lastScrollTopRef.current = container.scrollTop
    lastScrollHeightRef.current = container.scrollHeight

    let followFrame = null

    const onScroll = () => {
      const prevTop = lastScrollTopRef.current
      const prevHeight = lastScrollHeightRef.current
      const currentTop = container.scrollTop
      const currentHeight = container.scrollHeight
      const maxScrollTop = Math.max(0, currentHeight - container.clientHeight)
      const distanceFromBottom = Math.max(0, maxScrollTop - currentTop)
      const nearBottom = distanceFromBottom <= BOTTOM_THRESHOLD_PX
      const heightShrank = currentHeight < prevHeight - 2
      const scrolledUp = currentTop < prevTop - 2
      const scrolledDown = currentTop > prevTop + 1

      if (scrolledUp && !nearBottom && !heightShrank) {
        disableAutoFollow()
      } else if (
        !autoScrollEnabledRef.current &&
        distanceFromBottom <= RE_ENABLE_FOLLOW_PX &&
        scrolledDown &&
        performance.now() - lastUpwardInputAtRef.current > 250
      ) {
        enableAutoFollow()
      }

      if (isProgrammaticJumpRef.current && distanceFromBottom <= 8) {
        isProgrammaticJumpRef.current = false
        setIsJumping(false)
        clearJumpTimer()
      }

      syncScrollState()
    }

    const onScrollEnd = () => {
      if (!isProgrammaticJumpRef.current) return
      isProgrammaticJumpRef.current = false
      setIsJumping(false)
      clearJumpTimer()
      if (autoScrollEnabledRef.current) {
        container.scrollTo({ top: getLatestScrollTarget(container), behavior: 'auto' })
      }
      syncScrollState()
    }

    const onWheel = (event) => {
      if (event.deltaY < 0) {
        disableAutoFollow()
      }
    }

    const onTouchStart = (event) => {
      touchStartYRef.current = event.touches?.[0]?.clientY ?? null
    }

    const onTouchMove = (event) => {
      if (touchStartYRef.current === null || !event.touches?.[0]) return
      const currentY = event.touches[0].clientY
      if (currentY - touchStartYRef.current > 4) {
        disableAutoFollow()
      }
      touchStartYRef.current = currentY
    }

    const onPointerDown = (event) => {
      if (event.target === container && event.offsetX > container.clientWidth - 16) {
        isProgrammaticJumpRef.current = false
        setIsJumping(false)
        clearJumpTimer()
      }
    }

    const onKeyDown = (event) => {
      const active = document.activeElement
      const tag = active?.tagName
      if (tag === 'TEXTAREA' || tag === 'INPUT' || tag === 'SELECT' || active?.isContentEditable) {
        return
      }
      if (
        event.key === 'ArrowUp' ||
        event.key === 'PageUp' ||
        event.key === 'Home' ||
        (event.key === ' ' && event.shiftKey)
      ) {
        disableAutoFollow()
      }
    }

    const resizeObserver = new ResizeObserver(() => {
      if (followFrame !== null) window.cancelAnimationFrame(followFrame)
      followFrame = window.requestAnimationFrame(() => {
        followFrame = null
        if (autoScrollEnabledRef.current && !isProgrammaticJumpRef.current) {
          container.scrollTo({ top: getLatestScrollTarget(container), behavior: 'auto' })
        }
        syncScrollState()
      })
    })

    resizeObserver.observe(contentInner)
    container.addEventListener('scroll', onScroll, { passive: true })
    container.addEventListener('scrollend', onScrollEnd)
    container.addEventListener('wheel', onWheel, { passive: true })
    container.addEventListener('touchstart', onTouchStart, { passive: true })
    container.addEventListener('touchmove', onTouchMove, { passive: true })
    container.addEventListener('pointerdown', onPointerDown, { passive: true })
    window.addEventListener('keydown', onKeyDown)

    syncScrollState()

    return () => {
      if (followFrame !== null) window.cancelAnimationFrame(followFrame)
      clearJumpTimer()
      resizeObserver.disconnect()
      container.removeEventListener('scroll', onScroll)
      container.removeEventListener('scrollend', onScrollEnd)
      container.removeEventListener('wheel', onWheel)
      container.removeEventListener('touchstart', onTouchStart)
      container.removeEventListener('touchmove', onTouchMove)
      container.removeEventListener('pointerdown', onPointerDown)
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [clearJumpTimer, disableAutoFollow, enableAutoFollow, getLatestScrollTarget, syncScrollState])

  useLayoutEffect(() => {
    const chatChanged = prevChatIdRef.current !== activeChatId
    const messagesJustLoaded =
      !chatChanged && prevMessageCountRef.current === 0 && messages.length > 0
    const requestStarted =
      Boolean(activeRequestId) && activeRequestId !== prevRequestIdRef.current

    prevChatIdRef.current = activeChatId
    prevMessageCountRef.current = messages.length
    prevRequestIdRef.current = activeRequestId

    if (chatChanged) {
      enableAutoFollow()
      isProgrammaticJumpRef.current = false
      setIsJumping(false)
      clearJumpTimer()
      const frame = window.requestAnimationFrame(() => {
        scrollToLatest({ smooth: false })
      })
      return () => window.cancelAnimationFrame(frame)
    }

    if (messagesJustLoaded) {
      const frame = window.requestAnimationFrame(() => {
        scrollToLatest({ smooth: false })
      })
      return () => window.cancelAnimationFrame(frame)
    }

    if (requestStarted || (autoScrollEnabledRef.current && (lastMessageId || loading))) {
      const frame = window.requestAnimationFrame(() => {
        scrollToLatest({ smooth: true })
      })
      return () => window.cancelAnimationFrame(frame)
    }

    return undefined
  }, [
    activeChatId,
    activeRequestId,
    clearJumpTimer,
    enableAutoFollow,
    lastMessageId,
    loading,
    messages.length,
    scrollToLatest,
  ])

  const handleJumpToLatest = () => {
    scrollToLatest({ smooth: true })
  }

  const showJumpToLatest =
    Boolean(messages.length) && !isNearBottom && hasContentBelow && (!autoScrollEnabled || isJumping)
  const showGeneratingIndicator = showJumpToLatest && isGenerating

  return (
    <section className="chat-panel">
      <div className="chat-canvas-highlight" aria-hidden="true" />
      <div className="message-stream">
        <div className="chat-panel__inner" ref={contentInnerRef}>
          <AnimatePresence mode="popLayout">
            {messages.length ? (
              messages.map((message, index) => (
                <Message
                  key={message.id}
                  message={message}
                  index={index}
                  chatId={activeChatId}
                  hasLaterUserMessage={messages.slice(index + 1).some((entry) => entry.role === 'user')}
                  isLast={index === messages.length - 1}
                  sourceQuery={
                    messages
                      .slice(0, index)
                      .reverse()
                      .find((entry) => entry.role === 'user')?.content || ''
                  }
                />
              ))
            ) : (
              <motion.div
                key="empty"
                className="hero"
                initial={{ opacity: 0, y: 12 }}
                animate={{ opacity: 1, y: 0 }}
                transition={{ duration: 0.2 }}
              >
                <h2 className="hero__title">What would you like to know?</h2>
                <div className="hero__cards">
                  <button
                    type="button"
                    className="hero__card"
                    onClick={() => handleStarterDraft(FORMATS_QUESTION)}
                  >
                    <span className="hero__card-question">{FORMATS_QUESTION}</span>
                  </button>
                  <button
                    type="button"
                    className="hero__card"
                    onClick={() => handleStarterDraft('Show me available products')}
                  >
                    <span className="hero__card-question">Show me available products</span>
                  </button>
                  <button
                    type="button"
                    className="hero__card"
                    onClick={() => handleStarterDraft('What documents can I search?')}
                  >
                    <span className="hero__card-question">What documents can I search?</span>
                  </button>
                </div>
              </motion.div>
            )}
          </AnimatePresence>

          {loading && !isGenerating ? <Loader /> : null}
          <div ref={bottomRef} aria-hidden="true" />
        </div>
      </div>

      <div className="composer" ref={composerRef}>
        <JumpToLatest
          visible={showJumpToLatest}
          isGenerating={showGeneratingIndicator}
          onClick={handleJumpToLatest}
        />
        <InputBox
          ref={inputRef}
          value={value}
          onChange={(text) => setDraft(activeChatId, text)}
          onSubmit={async () => {
            if (isGenerating) return
            const prompt = value.trim()
            if (!prompt) return
            if (prompt === FORMATS_QUESTION) {
              await sendCannedPrompt(FORMATS_QUESTION, FORMATS_ANSWER)
            } else {
              await sendPrompt(prompt)
            }
            inputRef.current?.focus()
          }}
          onStop={() => {
            stopGeneration()
            inputRef.current?.focus()
          }}
          loading={isGenerating}
          disabled={isGenerating}
          cooldown={cooldown}
          footer={
            <>
              <ProviderStatus />
              <ModeSelector />
            </>
          }
        />
      </div>
    </section>
  )
}
