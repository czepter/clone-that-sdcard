import { useConfirmState } from "@/lib/confirm"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"

// One AlertDialog for the whole page. Callers use confirm() from lib/confirm and await the answer.
export function ConfirmHost() {
  const state = useConfirmState()
  const options = state?.options
  return (
    <AlertDialog
      open={state !== null}
      onOpenChange={(open) => {
        if (!open) state?.settle(false)
      }}
    >
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>{options?.title}</AlertDialogTitle>
          <AlertDialogDescription>{options?.body}</AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>{options?.cancelLabel}</AlertDialogCancel>
          <AlertDialogAction
            variant={options?.danger ? "destructive" : "default"}
            onClick={() => state?.settle(true)}
          >
            {options?.confirmLabel}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  )
}
