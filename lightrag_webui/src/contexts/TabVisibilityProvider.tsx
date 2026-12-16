import React, { useState, useEffect, useMemo } from 'react';
import { TabVisibilityContext } from './context';
import { TabVisibilityContextType } from './types';
import { useSettingsStore } from '@/stores/settings';
import { useMainSpaceStore } from '@/stores/mainSpace';

interface TabVisibilityProviderProps {
  children: React.ReactNode;
}

/**
 * Provider component for the TabVisibility context
 * Manages the visibility state of tabs throughout the application
 */
export const TabVisibilityProvider: React.FC<TabVisibilityProviderProps> = ({ children }) => {
  // Get current tab from settings store
  const currentTab = useSettingsStore.use.currentTab();
  // The gateway tabs exist only on the deployment's main space; sub-spaces
  // (named workspace) render without them (SiteHeader hides the triggers,
  // this provider keeps the content trees unmounted).
  const isMainSpace = useMainSpaceStore((state) => state.isMainSpace);

  // Initialize visibility state with all tabs visible
  const [visibleTabs, setVisibleTabs] = useState<Record<string, boolean>>(() => ({
    'documents': true,
    'knowledge-graph': true,
    'retrieval': true,
    'gateway-admin': true,
    'gateway-query': true
  }));

  // Keep all tabs visible because we use CSS to control TAB visibility instead of React.
  // TabContent sets its tab to false on unmount (cleanup); this effect resets them to true
  // whenever the current tab changes, acting as a safety net against stale false values.
  // Gateway tabs follow the main-space flag instead: on a sub-space they stay
  // unmounted (their content trees never load) even if the stored currentTab
  // still names one from an earlier session on the main space.
  useEffect(() => {
    const timer = setTimeout(() => setVisibleTabs((prev) => ({
      ...prev,
      'documents': true,
      'knowledge-graph': true,
      'retrieval': true,
      'gateway-admin': isMainSpace,
      'gateway-query': isMainSpace
    })), 0)
    return () => clearTimeout(timer)
  }, [currentTab, isMainSpace]);

  // Create the context value with memoization to prevent unnecessary re-renders
  const contextValue = useMemo<TabVisibilityContextType>(
    () => ({
      visibleTabs,
      setTabVisibility: (tabId: string, isVisible: boolean) => {
        setVisibleTabs((prev) => ({
          ...prev,
          [tabId]: isVisible,
        }));
      },
      isTabVisible: (tabId: string) => !!visibleTabs[tabId],
    }),
    [visibleTabs]
  );

  return (
    <TabVisibilityContext.Provider value={contextValue}>
      {children}
    </TabVisibilityContext.Provider>
  );
};

export default TabVisibilityProvider;
